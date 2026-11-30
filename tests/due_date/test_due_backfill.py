"""Tasks 5.1-5.3: backfill of received / calculated due dates on startup."""

from __future__ import annotations

from datetime import date, datetime, timezone

import due_factories as f


def _gmail_link(invoice, arrival_utc: datetime):
    from vim.gmail_tracking.models import GmailIngestedAttachment
    from vim_database.database import db
    from vim_database.models import GmailIngestedMessage

    msg = GmailIngestedMessage(
        GmailMessageId=f"gm-{invoice.InvoiceID}",
        Status="ingested",
        InternalDateMs=str(int(arrival_utc.timestamp() * 1000)),
    )
    db.session.add(msg)
    db.session.flush()
    db.session.add(GmailIngestedAttachment(
        IngestID=msg.IngestID, OriginalName="invoice.pdf", CapturedInvoiceID=invoice.InvoiceID,
    ))
    db.session.commit()


def _document(invoice, uploaded: datetime):
    from vim_database.database import db
    from vim_database.models import InvoiceDocument

    doc = InvoiceDocument(InvoiceID=invoice.InvoiceID, FileName="invoice.pdf",
                          FileType="PDF", StoragePath=f"uploads/{invoice.InvoiceID}.pdf")
    db.session.add(doc)
    db.session.flush()
    doc.UploadDate = uploaded
    db.session.commit()


def test_linked_gmail_invoice(ctx):
    from vim_database.migrate import backfill_due_dates

    inv = f.invoice(f.vendor(term_days=30))
    _document(inv, datetime(2026, 11, 20, 10, 0))
    _gmail_link(inv, datetime(2026, 11, 1, 19, 0, tzinfo=timezone.utc))  # 02-Nov 00:30 IST

    assert backfill_due_dates([]) == 1
    assert inv.ReceivedDate == date(2026, 11, 2)
    assert inv.ReceivedSource == "gmail"
    assert inv.CalculatedDueDate == date(2026, 12, 2)


def test_no_gmail_link_uses_upload_date(ctx):
    from vim_database.migrate import backfill_due_dates

    inv = f.invoice(f.vendor(term_days=30), terms="Net 10")
    _document(inv, datetime(2026, 10, 15, 18, 0))

    backfill_due_dates([])
    assert inv.ReceivedDate == date(2026, 10, 15)
    assert inv.ReceivedSource == "upload"
    assert inv.PaymentTermSource == "invoice"
    assert inv.CalculatedDueDate == date(2026, 10, 25)


def test_no_source_leaves_invoice_without_calculated_date(ctx):
    from vim_database.migrate import backfill_due_dates

    inv = f.invoice(f.vendor())
    assert backfill_due_dates([]) == 0
    assert inv.ReceivedDate is None
    assert inv.CalculatedDueDate is None


def test_second_run_changes_nothing(ctx):
    from vim_database.database import db
    from vim_database.migrate import backfill_due_dates

    inv = f.invoice(f.vendor(term_days=30))
    _document(inv, datetime(2026, 10, 15, 18, 0))
    backfill_due_dates([])

    inv.CalculatedDueDate = date(2030, 1, 1)   # marker: must survive
    db.session.commit()
    assert backfill_due_dates([]) == 0
    assert inv.CalculatedDueDate == date(2030, 1, 1)


def test_vendor_default_only_when_column_was_added(ctx):
    from vim_database.database import db
    from vim_database.migrate import backfill_due_dates

    v = f.vendor(term_days=None)
    backfill_due_dates(["vendor.PaymentTermDays"])
    db.session.refresh(v)
    assert v.PaymentTermDays == 30

    v.PaymentTermDays = None          # admin clears it later
    db.session.commit()
    backfill_due_dates([])            # a later start: column already existed
    db.session.refresh(v)
    assert v.PaymentTermDays is None


def test_startup_survives_failing_backfill(ctx, monkeypatch):
    import vim_database.migrate as migrate

    calls = {}
    monkeypatch.setattr(migrate, "sync_columns", lambda: calls.setdefault("sync", (["x.y"], [])))

    def boom(added):
        calls["backfill"] = added
        raise RuntimeError("backfill exploded")

    monkeypatch.setattr(migrate, "backfill_due_dates", boom)
    migrate.run_startup_migrations()      # must not raise
    assert calls["backfill"] == ["x.y"]


def test_startup_survives_failing_sync(ctx, monkeypatch):
    import vim_database.migrate as migrate

    seen = {}

    def bad_sync():
        raise RuntimeError("sync exploded")

    monkeypatch.setattr(migrate, "sync_columns", bad_sync)
    monkeypatch.setattr(migrate, "backfill_due_dates", lambda added: seen.setdefault("added", added))
    migrate.run_startup_migrations()
    assert seen["added"] == []


# ---------------------------------------------------------------- 7.4
def test_recompute_invoice_saved_under_earlier_order(ctx):
    from vim_database.database import db
    from vim_database.migrate import backfill_due_dates

    inv = f.invoice(f.vendor(term_days=30), due=date(2026, 3, 31),
                    received=date(2026, 11, 30), calculated=date(2026, 12, 30))
    inv.InvoiceDate = date(2026, 3, 1)
    inv.PaymentTermDays, inv.PaymentTermSource = 30, "vendor"
    db.session.commit()

    backfill_due_dates([])
    db.session.refresh(inv)
    assert (inv.PaymentTermDays, inv.PaymentTermSource) == (30, "dates")
    assert inv.CalculatedDueDate == date(2026, 12, 30)


def test_recompute_uses_new_gap(ctx):
    from vim_database.database import db
    from vim_database.migrate import backfill_due_dates

    inv = f.invoice(f.vendor(term_days=30), due=date(2026, 11, 16),
                    received=date(2026, 11, 20), calculated=date(2026, 12, 20))
    inv.PaymentTermDays, inv.PaymentTermSource = 30, "vendor"     # invoice date 01-Nov
    db.session.commit()

    backfill_due_dates([])
    db.session.refresh(inv)
    assert (inv.PaymentTermDays, inv.PaymentTermSource) == (15, "dates")
    assert inv.CalculatedDueDate == date(2026, 12, 5)


def test_vendor_sourced_without_printed_due_is_untouched(ctx):
    from vim_database.database import db
    from vim_database.migrate import backfill_due_dates

    v = f.vendor(term_days=30)
    inv = f.invoice(v, received=date(2026, 11, 20), calculated=date(2026, 12, 20))
    inv.PaymentTermDays, inv.PaymentTermSource = 30, "vendor"
    db.session.commit()
    v.PaymentTermDays = 60
    db.session.commit()

    backfill_due_dates([])
    db.session.refresh(inv)
    assert (inv.PaymentTermDays, inv.PaymentTermSource) == (30, "vendor")
    assert inv.CalculatedDueDate == date(2026, 12, 20)


def test_recompute_second_start_changes_nothing(ctx):
    from vim_database.database import db
    from vim_database.migrate import _recompute_from_printed_dates

    inv = f.invoice(f.vendor(), due=date(2026, 12, 1), received=date(2026, 11, 20))
    inv.PaymentTermSource = "vendor"
    db.session.commit()
    assert _recompute_from_printed_dates() == 1
    assert _recompute_from_printed_dates() == 0
