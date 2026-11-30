"""Tasks 1.1-1.3: schema for the calculated due date."""

from __future__ import annotations

import sqlite3

from sqlalchemy import inspect

NEW_COLUMNS = {
    "invoice.ReceivedDate",
    "invoice.ReceivedSource",
    "invoice.PaymentTermDays",
    "invoice.PaymentTermSource",
    "invoice.CalculatedDueDate",
    "vendor.PaymentTermDays",
}


def test_harness_smoke(ctx):
    from vim_database.database import db

    assert db.engine.url.database.endswith("test.sqlite")


def test_create_all_makes_document_receipt(ctx):
    from vim_database.database import db

    insp = inspect(db.engine)
    assert "document_receipt" in insp.get_table_names()
    cols = {c["name"] for c in insp.get_columns("document_receipt")}
    assert {"StoredFileName", "ReceivedAt", "Source", "GmailMessageId"} <= cols


def test_sync_columns_adds_exactly_the_new_columns(ctx):
    """Simulate an older database by dropping the new columns, then migrate."""
    from vim_database.database import db
    from vim_database.migrate import sync_columns

    db_file = db.engine.url.database
    db.session.remove()
    db.engine.dispose()
    con = sqlite3.connect(db_file)
    for label in NEW_COLUMNS:
        table, column = label.split(".")
        con.execute(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')
    con.commit()
    con.close()

    added, _skipped = sync_columns(verbose=False)
    assert set(added) == NEW_COLUMNS

    added_again, _ = sync_columns(verbose=False)
    assert added_again == []
