"""Issue #17: saving a run that is already saved must check the pages it refers to."""

from __future__ import annotations

import gzip
import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from scrapingstore.ledger.database import HISTORY_VERSION, DatabaseManager, RawBlobMismatch
from scrapingstore.sources.itch import DEFAULT_FEED_URL, parse_feed
from scrapingstore.sources.results import ScrapeRunResult, clean_products
from scrapingstore.transport.archive import ArchiveTransport

FEED = (Path(__file__).parent / "fixtures" / "itch" / "top-sellers-page-1.xml").read_bytes()
DETAIL = b"<html>a product's own page</html>"
DETAIL_URL = "https://example.itch.io/game"


class Saved:
    """A one-page feed run with one detail page, as saved in a ledger."""

    def __init__(self, tmp_path):
        self.path = tmp_path / "data" / "products.db"
        self.path.parent.mkdir()
        self.db = DatabaseManager(f"sqlite:///{self.path}")
        self.db.init_db()
        run = ScrapeRunResult(
            DEFAULT_FEED_URL,
            1,
            "static",
            source_name="itch",
            started_at=datetime(2026, 12, 8, 7, 23, tzinfo=timezone.utc),
        )
        run.pages.append(parse_feed(FEED, DEFAULT_FEED_URL, 1))
        run.finish("page_limit")
        self.products = clean_products(run.products)
        for product in self.products:
            product.last_run_id = run.run_id
        run.accepted_products = len(self.products)
        self.run_id = run.run_id
        self.page, self.detail = (hashlib.sha256(raw).hexdigest() for raw in (FEED, DETAIL))
        entry = {"url": DETAIL_URL, "status": "success", "raw_blob_sha256": self.detail}
        self.manifest = {
            **run.manifest(),
            "history_version": HISTORY_VERSION,
            "detail_pages": {"pages": [entry]},
        }
        self.save(raw_pages={1: FEED}, extra_blobs={DETAIL_URL: DETAIL})

    def save(self, **raw):
        self.db.save_collection(self.products, self.manifest, **raw)

    def sql(self, statement, *values):
        connection = sqlite3.connect(self.path)
        try:
            with connection:
                return connection.execute(statement, values).fetchall()
        finally:
            connection.close()

    def damage(self, sha, how):
        if how == "missing":
            self.sql("DELETE FROM rawpageblob WHERE sha256 = ?", sha)
        else:
            # SQLite keeps any type in any column: damage may leave text or a number there.
            content = {
                "other page": gzip.compress(b"another page"),
                "not gzip": b"not gzip",
                "text": "not gzip",
                "number": 1.5,
            }[how]
            self.sql("UPDATE rawpageblob SET content_gz = ? WHERE sha256 = ?", content, sha)

    def rows(self):
        return self.sql("SELECT * FROM rawpageblob ORDER BY sha256")


@pytest.fixture
def saved(tmp_path):
    saved = Saved(tmp_path)
    yield saved
    saved.db.close()


@pytest.mark.parametrize("which", ["page", "detail"])
@pytest.mark.parametrize("how", ["other page", "not gzip", "text", "number", "missing"])
def test_a_damaged_page_is_reported_and_then_repaired(saved, which, how):
    saved.damage(getattr(saved, which), how)
    damaged = saved.rows()

    error = ValueError if how == "missing" else RawBlobMismatch
    with pytest.raises(error, match="not archived" if how == "missing" else "no longer match"):
        saved.save()
    assert saved.rows() == damaged  # a refused save changes nothing

    saved.save(raw_pages={1: FEED}, extra_blobs={DETAIL_URL: DETAIL})
    assert saved.db.get_raw_blob(saved.page) == FEED
    assert saved.db.get_raw_blob(saved.detail) == DETAIL
    assert len(saved.db.list_runs()) == 1
    assert len(saved.db.get_run_products(saved.run_id)) == len(saved.products)


def test_bytes_that_do_not_match_the_recorded_checksum_never_repair_a_page(saved):
    saved.damage(saved.page, "other page")
    damaged = saved.rows()
    with pytest.raises(ValueError, match="the manifest refers to"):
        saved.save(raw_pages={1: FEED + b" "}, extra_blobs={DETAIL_URL: DETAIL})
    assert saved.rows() == damaged


def test_saving_an_intact_run_again_changes_nothing(saved):
    before = saved.rows()
    saved.save()
    saved.save(raw_pages={1: FEED}, extra_blobs=[DETAIL, b"a page the run does not name"])
    assert saved.rows() == before


@pytest.mark.parametrize("how", ["other page", "text"])
def test_reparse_says_that_the_only_page_is_damaged(saved, tmp_path, monkeypatch, how):
    """It said "no archived raw HTML blobs", as if the page had never been kept."""
    saved.damage(saved.page, how)
    with pytest.raises(RawBlobMismatch, match="raw_blob_corrupt"):
        ArchiveTransport(saved.db).replay(saved.run_id)

    from scrapingstore.cli.app import app

    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    result = CliRunner().invoke(app, ["reparse", saved.run_id])
    assert result.exit_code == 1
    assert "raw_blob_corrupt" in result.output

    saved.damage(saved.page, "missing")
    with pytest.raises(ValueError, match="no archived raw HTML blobs"):
        ArchiveTransport(saved.db).replay(saved.run_id)
