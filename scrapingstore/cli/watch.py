"""Evaluate a local watchlist without collecting or publishing anything."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Optional

import typer
from sqlalchemy import inspect
from sqlalchemy.exc import SQLAlchemyError

from scrapingstore.analytics.watch import Alert, confirmed_alerts, read_watchlist
from scrapingstore.io_utils import atomic_write_text
from scrapingstore.ledger.database import DatabaseManager
from scrapingstore.report.generator import render_watch_report


def _valid_receipts(db: sqlite3.Connection) -> bool:
    """Delivery IDs must retain their text and compare byte for byte."""
    expected = ("baseline", "target", "source_key", "kind")
    columns = db.execute("PRAGMA table_info(delivered)").fetchall()
    if [(row[5], row[1]) for row in columns] != list(enumerate(expected, 1)):
        return False
    for column in columns:
        # SQLite checks for INT before the text affinity markers.
        declaration = column[2].upper()
        if "INT" in declaration or not any(t in declaration for t in ("CHAR", "CLOB", "TEXT")):
            return False
    # SQLite can select another unique index for the same conflict target.
    # Every uniqueness constraint must distinguish all four delivery fields.
    for (index,) in db.execute("SELECT name FROM pragma_index_list('delivered') WHERE [unique]"):
        binary = db.execute(
            "SELECT name FROM pragma_index_xinfo(?) WHERE key AND coll = 'BINARY' COLLATE NOCASE",
            (index,),
        )
        if not set(expected).issubset(name for (name,) in binary):
            return False
    return True


@contextmanager
def _unseen(path: Path, alerts: list[Alert], preview: bool) -> Iterator[list[Alert]]:
    """Serialize competing deliveries and roll back receipts if output fails."""
    if preview or not alerts:
        yield alerts
        return
    new_file = not path.exists()
    with closing(sqlite3.connect(path)) as db, db:
        if new_file:
            # Leave a valid empty schema if the very first output rolls back.
            db.execute(
                "CREATE TABLE IF NOT EXISTS delivered (baseline TEXT, target TEXT, "
                "source_key TEXT, kind TEXT, PRIMARY KEY (baseline, target, source_key, kind))"
            )
        db.execute("BEGIN IMMEDIATE")
        if not _valid_receipts(db):
            raise ValueError(
                f"Invalid watch receipts in {path}. Restore the file or use --preview."
            )
        fresh = []
        for alert in alerts:
            inserted = db.execute(
                "INSERT INTO delivered (baseline, target, source_key, kind) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (baseline, target, source_key, kind) DO NOTHING",
                (alert.old_run_id, alert.new_run_id, alert.source_key, alert.kind),
            )
            if inserted.rowcount:
                fresh.append(alert)
        yield fresh


def watch(
    old: str = typer.Argument("@prev", help="Earlier saved run"),
    new: str = typer.Argument("@latest", help="Later saved run"),
    file: Path = typer.Option(Path("watchlist.toml"), "--file", "-f", help="Local TOML watchlist"),
    report: Optional[Path] = typer.Option(
        None, "--report", help="Write all matches to a local HTML dashboard"
    ),
    preview: bool = typer.Option(
        False, "--preview", help="Show all matches without reading or updating receipts"
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit structured events with full evidence IDs"
    ),
) -> None:
    """Check saved runs for new price drops and restocks. Never fetches pages."""
    db = DatabaseManager()
    try:
        rules = read_watchlist(file)
        if report and (
            report.suffix.lower() not in {".htm", ".html"}
            or report.resolve() == file.resolve()
            or (
                db.engine.url.database
                and report.resolve() == Path(db.engine.url.database).resolve()
            )
        ):
            raise ValueError("Choose a separate .html file for the watch report")
        ledger = db.engine.url.database
        if db.engine.dialect.name == "sqlite" and ledger and not Path(ledger).is_file():
            raise ValueError(
                "No saved ledger found. Point SCRAPINGSTORE_HOME at a collection first."
            )
        if not inspect(db.engine).has_table("collectionrun"):
            raise ValueError("This ledger has no saved runs.")
        old_id = db.resolve_run_id(old)
        new_id = db.resolve_run_id(new)
        baseline = db.get_run(old_id) or {}
        target = db.get_run(new_id) or {}
        alerts = confirmed_alerts(
            baseline, target, db.get_run_products(old_id), db.get_run_products(new_id), rules
        )
        receipts = file.with_name(file.name + ".seen.sqlite3")
        with _unseen(receipts, alerts, preview) as fresh:
            if report:
                atomic_write_text(report, render_watch_report(baseline, target, alerts))
            if as_json:
                payload = {
                    "old_run_id": old_id,
                    "new_run_id": new_id,
                    "already_seen": len(alerts) - len(fresh),
                    "events": [asdict(event) for event in fresh],
                }
                typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
            else:
                typer.echo(f"Watch {old_id} → {new_id}")
                for event in fresh:
                    label = "Price drop" if event.kind == "price_drop" else "Restock"
                    typer.echo(f"{label}  {event.name}  {event.transition}  [{event.source_key}]")
                typer.echo(f"{len(fresh)} alerts · {len(alerts) - len(fresh)} already seen")
                if report:
                    typer.echo(f"All matches: {report}")
    except (OSError, ValueError, sqlite3.Error, SQLAlchemyError) as exc:
        typer.echo(f"Watch failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        db.close()
