"""Archive transport: replay content-addressed raw HTML blobs for time-travel reparsing."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional
from uuid import uuid4

from scrapingstore import PARSER_VERSION
from scrapingstore.io_utils import as_utc
from scrapingstore.ledger.database import HISTORY_VERSION, DatabaseManager, RawBlobMismatch
from scrapingstore.ledger.models import Product
from scrapingstore.sources.base import SourceAdapter
from scrapingstore.sources.oxylabs import OxylabsAdapter
from scrapingstore.sources.registry import adapter_for_source
from scrapingstore.sources.results import (
    PageResult,
    ScrapeRunResult,
    clean_products,
)
from scrapingstore.transport.details import (
    FetchOutcome,
    resolve_detail_stock,
    supports_detail_stock,
)


class ArchiveTransport:
    """Replays stored RawPageBlob HTML through a given SourceAdapter without network access."""

    def __init__(self, db: DatabaseManager, adapter: Optional[SourceAdapter] = None):
        self.db = db
        self._explicit_adapter = adapter
        self.adapter: SourceAdapter = adapter or OxylabsAdapter()

    def replay(self, run_id: str) -> ScrapeRunResult:
        manifest = self.db.get_run(run_id)
        if manifest is None:
            raise ValueError(f"Collection run {run_id!r} was not found")
        if self._explicit_adapter is None:
            # Read the archive with the parser of the source that collected it.
            self.adapter = adapter_for_source(manifest.get("source_name"))
        page_records = self.db.get_run_pages(run_id)
        if not page_records:
            raise ValueError(f"Collection run {run_id!r} has no archived page records to reparse")

        started_raw = str(manifest["started_at"])
        if started_raw.endswith("Z"):
            started_raw = started_raw[:-1] + "+00:00"
        original_started = as_utc(datetime.fromisoformat(started_raw))

        replayed = ScrapeRunResult(
            source_url=str(manifest.get("source_url", "")),
            requested_pages=manifest.get("scope", {}).get("requested_pages"),
            scraper_type="archive_reparse",
            source_name=str(manifest.get("source_name", getattr(self.adapter, "name", "oxylabs"))),
            started_at=original_started,
            configuration={
                "reparsed_from": run_id,
                "parser_version": PARSER_VERSION,
                "adapter": getattr(self.adapter, "name", "oxylabs"),
            },
        )

        blobs_found = 0
        for rec in page_records:
            if rec.outside_scope:
                continue
            try:
                raw_bytes = (
                    self.db.get_raw_blob(rec.raw_blob_sha256) if rec.raw_blob_sha256 else None
                )
                blob_error = "raw_blob_missing: raw HTML was not archived for this page"
            except RawBlobMismatch as exc:
                raw_bytes, blob_error = None, f"raw_blob_corrupt: {exc}"
            if raw_bytes is None:
                page = PageResult(rec.page_number, rec.url, status="failed", errors=[blob_error])
            else:
                blobs_found += 1
                page = self.adapter.parse_page(raw_bytes, rec.url, rec.page_number)
                page.http_status = rec.http_status
                page.attempts = 1
                page.elapsed_ms = 0.0
                for prod in page.products:
                    prod.scraped_at = original_started
            replayed.pages.append(page)

        if blobs_found == 0:
            corrupt = [e for page in replayed.pages for e in page.errors if "raw_blob_corrupt" in e]
            if corrupt:
                raise RawBlobMismatch(
                    f"Collection run {run_id!r} has no readable archived page to reparse: "
                    f"{corrupt[0]}"
                )
            raise ValueError(f"Collection run {run_id!r} has no archived raw HTML blobs to reparse")

        replayed.finish(str(manifest.get("stop_reason", "source_end")))
        self._replay_detail_pages(manifest, replayed)
        return replayed

    def _replay_detail_pages(self, manifest: Dict[str, Any], replayed: ScrapeRunResult) -> None:
        """Re-read stock from the archived detail pages of a --stock-from-details run.

        Uses the same policy as collection (`resolve_detail_stock`), fed with what the
        original run recorded instead of the network: a recorded failure stays a failure, a
        page whose HTML was not kept is reported as missing from the archive, and a product
        the original run never looked up gets no stock.
        """
        section = manifest.get("detail_pages")
        if not isinstance(section, dict):
            return
        recorded: Dict[str, Dict[str, Any]] = {}
        for entry in section.get("pages", []):
            url = str(entry.get("url") or "")
            if url and url not in recorded:
                recorded[url] = entry
        can_parse = supports_detail_stock(self.adapter)

        def from_archive(url: str) -> FetchOutcome:
            entry = recorded.get(url)
            if entry is None:
                return FetchOutcome(
                    errors=["not_recorded: the original run has no detail page for this URL"],
                    reason="the original run did not read this product's detail page",
                )
            outcome = FetchOutcome(
                http_status=entry.get("http_status"),
                attempts=int(entry.get("attempts") or 0),
                elapsed_ms=0.0,
            )
            if entry.get("status") == "skipped":
                outcome.skipped = True
                outcome.errors = [str(e) for e in entry.get("errors") or []]
                outcome.reason = entry.get("failure_reason")
                return outcome
            if entry.get("status") != "success":
                outcome.errors = [str(e) for e in entry.get("errors") or []] or ["no response"]
                outcome.reason = entry.get("failure_reason")
                return outcome
            sha = entry.get("raw_blob_sha256")
            try:
                raw = self.db.get_raw_blob(str(sha)) if sha else None
            except RawBlobMismatch as exc:
                outcome.errors = [f"raw_blob_corrupt: {exc}"]
                outcome.reason = "archived detail page does not match its checksum"
                return outcome
            if raw is None:
                outcome.errors = ["raw_blob_missing: detail page HTML was not archived"]
                outcome.reason = "archived detail page missing"
            elif not can_parse:
                outcome.errors = [f"the {self.adapter.name} parser cannot read detail pages"]
                outcome.reason = "no detail-page parser for this source"
            else:
                outcome.content = raw
            return outcome

        resolve_detail_stock(replayed, self.adapter, from_archive)


def _category_tags(p: Product) -> List[str]:
    return list(p.categories or ([p.category] if p.category else []))


def _has_real_image(p: Product) -> bool:
    return bool(p.image_url and not p.image_url.strip().lower().startswith("data:"))


def reparse_run(
    db: DatabaseManager,
    run_ref: str,
    *,
    adapter: Optional[SourceAdapter] = None,
    apply: bool = False,
) -> Dict[str, Any]:
    """Replay archived HTML for run_ref and compute a Parser Diff before optional commit."""
    run_id = db.resolve_run_id(run_ref)
    original_products = db.get_run_products(run_id)
    transport = ArchiveTransport(db, adapter=adapter)
    replayed = transport.replay(run_id)
    new_products = clean_products(replayed.products, warnings=replayed.errors)

    old_by_key = {p.source_key: p for p in original_products}
    new_by_key = {p.source_key: p for p in new_products}

    images_recovered = 0
    categories_recovered = 0
    prices_recovered = 0
    prices_changed = 0
    availability_changed = 0
    categories_changed = 0

    for key, new_p in new_by_key.items():
        old_p = old_by_key.get(key)
        if old_p is None:
            continue
        if not _has_real_image(old_p) and _has_real_image(new_p):
            images_recovered += 1
        if not old_p.category and new_p.category:
            categories_recovered += 1
        if old_p.price is None and new_p.price is not None:
            prices_recovered += 1
        elif old_p.price != new_p.price:
            prices_changed += 1
        if old_p.availability != new_p.availability:
            availability_changed += 1
        if _category_tags(old_p) != _category_tags(new_p):
            categories_changed += 1

    committed_run_id: Optional[str] = None
    if apply:
        replayed.run_id = str(uuid4())
        for prod in new_products:
            prod.last_run_id = replayed.run_id
            # The same observation read again: with its original time it replaces that row in
            # the catalog, but never one that a later run saved.
            original = old_by_key.get(prod.source_key)
            if original is not None:
                prod.scraped_at = as_utc(original.scraped_at)
        replayed.accepted_products = len(new_products)
        manifest = {**replayed.manifest(), "history_version": HISTORY_VERSION}
        db.save_collection(
            new_products,
            manifest,
            raw_pages=replayed.raw_pages,
            extra_blobs=replayed.raw_detail_pages,
        )
        committed_run_id = replayed.run_id

    return {
        "source_run_id": run_id,
        "parser_version": PARSER_VERSION,
        "pages_replayed": len(replayed.pages),
        "original_products": len(original_products),
        "reparsed_products": len(new_products),
        "parser_diff": {
            "images_recovered": images_recovered,
            "categories_recovered": categories_recovered,
            "prices_recovered": prices_recovered,
            "prices_changed": prices_changed,
            "availability_changed": availability_changed,
            "categories_changed": categories_changed,
        },
        "applied": apply,
        "new_run_id": committed_run_id,
    }
