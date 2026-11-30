"""Additive schema migration for the SQLite database.

db.create_all() creates missing tables but never alters existing ones, so a
column added to a model after the database file was created stays missing and
every query touching it fails with "no such column". This adds those columns.

Only nullable columns are added, and nothing is ever dropped, renamed, or
retyped, so running it against an up-to-date database is a no-op.
"""

from sqlalchemy import inspect, text
from vim_logger import get_logger

from vim_database.database import db

logger = get_logger("vim.database.migrate")


def sync_columns(verbose: bool = True) -> tuple[list[str], list[str]]:
    """
    Add model columns that are missing from existing tables.

    Returns (added, skipped) as "table.column" strings. Skipped columns are
    NOT NULL ones, which cannot be added to a table that already has rows
    without a value to backfill; those need a hand-written migration.
    """
    inspector = inspect(db.engine)
    existing_tables = set(inspector.get_table_names())
    dialect = db.engine.dialect

    added: list[str] = []
    skipped: list[str] = []

    for table_name, table in db.metadata.tables.items():
        if table_name not in existing_tables:
            continue

        present = {col["name"] for col in inspector.get_columns(table_name)}

        for column in table.columns:
            if column.name in present:
                continue

            label = f"{table_name}.{column.name}"

            if column.primary_key or not column.nullable:
                skipped.append(label)
                continue

            column_type = column.type.compile(dialect=dialect)
            db.session.execute(
                text(
                    f'ALTER TABLE "{table_name}" '
                    f'ADD COLUMN "{column.name}" {column_type}'
                )
            )
            added.append(label)

    if added:
        db.session.commit()

    if added:
        logger.info("[MIGRATE] Schema migration added %d column(s): %s", len(added), ", ".join(added))
    if skipped:
        logger.warning(
            "[MIGRATE] Schema migration skipped %d NOT NULL column(s) (needs a manual backfill): %s",
            len(skipped), ", ".join(skipped)
        )

    return added, skipped


# --------------------------------------------------------------------------
# Calculated due date backfill (change: add-calculated-due-date)
# --------------------------------------------------------------------------
_BACKFILL_BATCH = 200


def backfill_due_dates(added: list[str] | tuple = ()) -> int:
    """
    Give existing invoices a received date and calculated due date.

    Vendors get the 30-day default only on the start that created
    vendor.PaymentTermDays, so an admin clearing the field later is kept.
    Invoices are touched only while ReceivedDate is NULL, so a second run
    changes nothing. Returns the number of invoices filled.
    """
    from sqlalchemy import func

    from vim.extraction.due_date import DEFAULT_TERM_DAYS, apply_due_date, gmail_ms_to_ist
    from vim.extraction.receipts import SOURCE_GMAIL, SOURCE_UPLOAD
    from vim.gmail_tracking.models import GmailIngestedAttachment
    from vim_database.models import GmailIngestedMessage, Invoice, InvoiceDocument, Vendor

    if "vendor.PaymentTermDays" in added:
        count = Vendor.query.filter(Vendor.PaymentTermDays.is_(None)).update(
            {Vendor.PaymentTermDays: DEFAULT_TERM_DAYS}, synchronize_session=False
        )
        db.session.commit()
        logger.info("[MIGRATE] Set %d vendor(s) to the %d-day default term", count, DEFAULT_TERM_DAYS)

    _recompute_from_printed_dates()

    pending = Invoice.query.filter(Invoice.ReceivedDate.is_(None)).all()
    if not pending:
        return 0
    ids = [inv.InvoiceID for inv in pending]

    # Earliest linked Gmail arrival per invoice (InternalDateMs is a string).
    gmail_ms: dict[int, int] = {}
    for invoice_id, ms in (
        db.session.query(GmailIngestedAttachment.CapturedInvoiceID, GmailIngestedMessage.InternalDateMs)
        .join(GmailIngestedMessage, GmailIngestedMessage.IngestID == GmailIngestedAttachment.IngestID)
        .filter(GmailIngestedAttachment.CapturedInvoiceID.in_(ids))
        .all()
    ):
        try:
            value = int(ms or 0)
        except ValueError:
            continue
        if value and (invoice_id not in gmail_ms or value < gmail_ms[invoice_id]):
            gmail_ms[invoice_id] = value

    uploaded = dict(
        db.session.query(InvoiceDocument.InvoiceID, func.min(InvoiceDocument.UploadDate))
        .filter(InvoiceDocument.InvoiceID.in_(ids))
        .group_by(InvoiceDocument.InvoiceID)
        .all()
    )

    filled = 0
    for i, inv in enumerate(pending, start=1):
        if inv.InvoiceID in gmail_ms:
            inv.ReceivedDate = gmail_ms_to_ist(gmail_ms[inv.InvoiceID]).date()
            inv.ReceivedSource = SOURCE_GMAIL
        elif uploaded.get(inv.InvoiceID) is not None:
            inv.ReceivedDate = uploaded[inv.InvoiceID].date()
            inv.ReceivedSource = SOURCE_UPLOAD
        else:
            continue
        apply_due_date(inv)
        filled += 1
        if i % _BACKFILL_BATCH == 0:
            db.session.commit()
    db.session.commit()
    logger.info("[MIGRATE] Backfilled received/calculated due date on %d invoice(s)", filled)
    return filled


def _recompute_from_printed_dates() -> int:
    """
    Rows saved before printed dates became the first term source keep their
    old source. Recompute those whose printed dates are usable. Safe on every
    start: such rows depend only on the invoice's own dates, never on the
    vendor master, so vendor-term edits still do not reach existing invoices.
    """
    from sqlalchemy import or_

    from vim.extraction.due_date import SOURCE_DATES, apply_due_date, terms_from_dates
    from vim_database.models import Invoice

    candidates = Invoice.query.filter(
        Invoice.ReceivedDate.isnot(None),
        or_(Invoice.PaymentTermSource.is_(None), Invoice.PaymentTermSource != SOURCE_DATES),
    ).all()
    changed = 0
    for inv in candidates:
        if terms_from_dates(inv.InvoiceDate, inv.DueDate) is None:
            continue
        apply_due_date(inv)
        changed += 1
    if changed:
        db.session.commit()
        logger.info("[MIGRATE] Recomputed %d invoice(s) from printed dates", changed)
    return changed


def run_startup_migrations() -> None:
    """Column sync then due-date backfill. Each step logs and never stops startup."""
    added: list[str] = []
    try:
        added, _skipped = sync_columns()
    except Exception as e:
        db.session.rollback()
        logger.error("schema migration FAILED: %s", e)
    try:
        backfill_due_dates(added)
    except Exception as e:
        db.session.rollback()
        logger.error("due date backfill FAILED: %s", e)
