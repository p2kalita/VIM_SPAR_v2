"""Tasks 3.1-3.4: received date captured at staging and applied on insert."""

from __future__ import annotations

import io
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

import due_factories as f


# --------------------------------------------------------------------------
# 3.1 Gmail ingest
# --------------------------------------------------------------------------
class _Exec:
    def __init__(self, value):
        self._value = value

    def execute(self):
        return self._value


class _FakeMessages:
    def __init__(self, message_id, internal_ms):
        self.message_id = message_id
        self.internal_ms = internal_ms

    def list(self, **_kw):
        return _Exec({"messages": [{"id": self.message_id}]})

    def get(self, *, userId, id, format, **_kw):
        payload = {"headers": [
            {"name": "From", "value": "ap@vendor.test"},
            {"name": "Subject", "value": "Invoices"},
        ]}
        return _Exec({"id": id, "threadId": "t1", "internalDate": str(self.internal_ms),
                      "payload": payload})


class _FakeGmail:
    def __init__(self, message_id, internal_ms):
        self._messages = _FakeMessages(message_id, internal_ms)

    def users(self):
        return self

    def messages(self):
        return self._messages


def _stage_to(tmp_path):
    def stage(original_name, data):
        dest = tmp_path / f"{len(list(tmp_path.iterdir())):04d}_{original_name}"
        dest.write_bytes(data)
        return dest, original_name
    return stage


def test_gmail_ingest_records_one_receipt_per_attachment(ctx, tmp_path, monkeypatch):
    from vim.extraction import jobs
    from vim.extraction import service as extraction_service
    from vim.gmail import service as gmail
    from vim_database.database import db
    from vim_database.models import DocumentReceipt, GmailAccount

    db.session.add(GmailAccount(Email="ap@buyer.test", TokenJson="{}", Enabled=True))
    db.session.commit()

    arrival = datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc)   # 01-Dec 01:30 IST
    ms = int(arrival.timestamp() * 1000)
    staging = tmp_path / "staged"
    staging.mkdir()

    started = {}
    monkeypatch.setattr(gmail, "_gmail_service", lambda row: _FakeGmail("gm-1", ms))
    monkeypatch.setattr(gmail, "_download_attachments", lambda svc, full: [
        ("a.pdf", b"%PDF a"), ("b.pdf", b"%PDF b"), ("c.pdf", b"%PDF c"),
    ])
    monkeypatch.setattr(extraction_service, "stage_bytes", _stage_to(staging))
    monkeypatch.setattr(jobs, "create_job", lambda staged: "job-1")

    def start_job(app, job_id, staged):
        # The receipts must already be committed when the worker starts.
        started["receipts"] = DocumentReceipt.query.count()
    monkeypatch.setattr(jobs, "start_job", start_job)

    summary = gmail._sync_inbox_locked(ctx, {"checked": 0, "skipped": 0, "ingested": 0,
                                             "errors": 0, "jobs": []})

    assert summary["ingested"] == 1
    assert started["receipts"] == 3
    rows = DocumentReceipt.query.all()
    assert {r.Source for r in rows} == {"gmail"}
    assert {r.GmailMessageId for r in rows} == {"gm-1"}
    assert {r.ReceivedAt.date() for r in rows} == {date(2026, 12, 1)}


# --------------------------------------------------------------------------
# 3.2 Manual upload
# --------------------------------------------------------------------------
def test_manual_upload_records_upload_receipt(app, admin_client, tmp_path, monkeypatch):
    from vim.extraction import config as extraction_config
    from vim.extraction import jobs
    from vim.extraction import service as extraction_service
    from vim_database.models import DocumentReceipt

    staged_path = tmp_path / "abc123_invoice.pdf"

    def stage_upload(file_storage):
        staged_path.write_bytes(file_storage.read())
        return staged_path, "invoice.pdf"

    monkeypatch.setattr(extraction_config, "_read_keys", lambda: ("llama", "groq"))
    monkeypatch.setattr(extraction_service, "stage_upload", stage_upload)
    monkeypatch.setattr(jobs, "create_job", lambda staged: "job-up")
    monkeypatch.setattr(jobs, "start_job", lambda app_, job_id, staged: None)

    resp = admin_client.post(
        "/admin/invoice_upload",
        data={"invoice_files": (io.BytesIO(b"%PDF-1.4"), "invoice.pdf")},
        content_type="multipart/form-data",
    )
    assert resp.status_code in (302, 303)

    with app.app_context():
        row = DocumentReceipt.query.filter_by(StoredFileName="abc123_invoice.pdf").one()
        assert row.Source == "upload"
        assert row.GmailMessageId is None


# --------------------------------------------------------------------------
# 3.3 / 3.4 insert_record
# --------------------------------------------------------------------------
def _record(vendor, stored_name, *, terms=None, due=None):
    return {
        "file_name": "invoice.pdf",
        "file_path": str(Path("uploads/invoices") / stored_name),
        "invoice_number": "INV-100",
        "invoice_date": "2026-11-28",
        "due_date": due,
        "payment_terms": terms,
        "total_due": 100,
        "currency": "INR",
        "vendor_name": vendor.VendorName,
        "vendor_id": vendor.VendorID,
        "po_number": None,
    }


@pytest.fixture
def frozen_today(monkeypatch):
    """Make get_ist_now() return a fixed instant for the fallback path."""
    import vim.timezone as tz

    state = {"now": datetime(2026, 12, 9, 12, 0)}
    monkeypatch.setattr(tz, "get_ist_now", lambda: state["now"])
    return state


def _insert(record):
    from vim.extraction.load import insert_record
    from vim_database.database import db

    inv = insert_record(record)
    db.session.commit()
    return inv


def test_insert_uses_gmail_receipt(ctx):
    v = f.vendor(term_days=45)
    f.receipt("s1_invoice.pdf", datetime(2026, 12, 1, 10, 15))
    inv = _insert(_record(v, "s1_invoice.pdf"))
    assert inv.ReceivedDate == date(2026, 12, 1)
    assert inv.ReceivedSource == "gmail"
    assert (inv.PaymentTermDays, inv.PaymentTermSource) == (45, "vendor")
    assert inv.CalculatedDueDate == date(2027, 1, 15)


def test_insert_without_receipt_falls_back_to_upload_now(ctx, frozen_today):
    v = f.vendor()
    inv = _insert(_record(v, "s2_invoice.pdf", terms="Net 15"))
    assert inv.ReceivedDate == date(2026, 12, 9)
    assert inv.ReceivedSource == "upload"
    assert inv.PaymentTermSource == "invoice"
    assert inv.CalculatedDueDate == date(2026, 12, 24)


def test_printed_due_date_is_kept(ctx):
    v = f.vendor()
    f.receipt("s5_invoice.pdf", datetime(2026, 12, 1, 9, 0))
    inv = _insert(_record(v, "s5_invoice.pdf", due="2026-12-20"))
    assert inv.DueDate == date(2026, 12, 20)
    # Printed dates 28-Nov -> 20-Dec give 22 days, restarted on 01-Dec.
    assert inv.PaymentTermSource == "dates"
    assert inv.CalculatedDueDate == date(2026, 12, 23)


def test_reextraction_keeps_received_date(ctx, frozen_today):
    v = f.vendor()
    f.receipt("s3_invoice.pdf", datetime(2026, 12, 1, 10, 0))
    first = _insert(_record(v, "s3_invoice.pdf"))
    assert first.ReceivedDate == date(2026, 12, 1)

    frozen_today["now"] = datetime(2026, 12, 9, 12, 0)
    again = _insert(_record(v, "s3_invoice.pdf", terms="Net 10"))
    assert again.InvoiceID == first.InvoiceID
    assert again.ReceivedDate == date(2026, 12, 1)
    assert again.CalculatedDueDate == date(2026, 12, 11)


def test_held_document_keeps_original_received_date(ctx, frozen_today):
    """Receipt written on day 1; invoice saved on day 5 after vendor approval."""
    v = f.vendor()
    f.receipt("s4_invoice.pdf", datetime(2026, 12, 1, 8, 0))
    frozen_today["now"] = datetime(2026, 12, 5, 16, 0)
    inv = _insert(_record(v, "s4_invoice.pdf"))
    assert inv.ReceivedDate == date(2026, 12, 1)
    assert inv.CalculatedDueDate == date(2026, 12, 31)


# --------------------------------------------------------------------------
# Outlook ingest (change add-outlook-ingest, task 2.2)
# --------------------------------------------------------------------------
def test_insert_uses_outlook_receipt_ist_date(ctx):
    """Graph receivedDateTime 30-Nov 20:00 UTC is 01-Dec 01:30 IST."""
    from vim.extraction.due_date import graph_iso_to_ist
    from vim.extraction.receipts import SOURCE_OUTLOOK

    v = f.vendor(term_days=30)
    f.receipt("o1_invoice.pdf", graph_iso_to_ist("2026-11-30T20:00:00Z"), source=SOURCE_OUTLOOK)
    inv = _insert(_record(v, "o1_invoice.pdf"))
    assert inv.ReceivedDate == date(2026, 12, 1)
    assert inv.ReceivedSource == "outlook"
    assert inv.CalculatedDueDate == date(2026, 12, 31)


def test_outlook_attachments_share_received_date(ctx):
    from vim.extraction.due_date import graph_iso_to_ist
    from vim.extraction.receipts import SOURCE_OUTLOOK, record_receipts

    received = graph_iso_to_ist("2026-12-01T04:45:00Z")   # 10:15 IST
    names = ["o2_a.pdf", "o2_b.pdf", "o2_c.pdf"]
    record_receipts([Path("uploads/invoices") / n for n in names],
                    source=SOURCE_OUTLOOK, received_at=received)

    invoices = []
    for i, name in enumerate(names):
        v = f.vendor(name=f"Outlook Vendor {i}")
        rec = _record(v, name)
        rec["invoice_number"] = f"INV-O{i}"
        invoices.append(_insert(rec))
    assert {inv.ReceivedDate for inv in invoices} == {date(2026, 12, 1)}
    assert {inv.ReceivedSource for inv in invoices} == {"outlook"}
