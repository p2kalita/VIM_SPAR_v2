"""Tasks 4.1-4.3: vendor payment term field and recalculation triggers."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

import due_factories as f


def _vendor_form(v, term):
    return {
        "vendor_name": v.VendorName,
        "gst_number": v.GSTNumber,
        "address": "",
        "email": v.Email,
        "phone": "",
        "status": "1",
        "payment_term_days": term,
    }


def test_vendor_edit_shows_term_field(app, admin_client):
    with app.app_context():
        vid = f.vendor(term_days=30).VendorID
    html = admin_client.get(f"/admin/vendors/edit/{vid}").get_data(as_text=True)
    assert 'name="payment_term_days"' in html
    assert 'value="30"' in html


def test_vendor_edit_saves_term(app, admin_client):
    from vim_database.database import db
    from vim_database.models import Vendor

    with app.app_context():
        v = f.vendor(term_days=30)
        vid, form = v.VendorID, _vendor_form(v, "45")
    resp = admin_client.post(f"/admin/vendors/edit/{vid}", data=form)
    assert resp.status_code == 302
    with app.app_context():
        assert db.session.get(Vendor, vid).PaymentTermDays == 45


def test_vendor_edit_blank_term_stores_null(app, admin_client):
    from vim_database.database import db
    from vim_database.models import Vendor

    with app.app_context():
        v = f.vendor(term_days=30)
        vid, form = v.VendorID, _vendor_form(v, "")
    admin_client.post(f"/admin/vendors/edit/{vid}", data=form)
    with app.app_context():
        assert db.session.get(Vendor, vid).PaymentTermDays is None


@pytest.mark.parametrize("bad", ["-5", "abc", "366", "12.5"])
def test_vendor_edit_rejects_invalid_term(app, admin_client, bad):
    from vim_database.database import db
    from vim_database.models import Vendor

    with app.app_context():
        v = f.vendor(term_days=30)
        vid, form = v.VendorID, _vendor_form(v, bad)
        form["vendor_name"] = "Renamed"
    resp = admin_client.post(f"/admin/vendors/edit/{vid}", data=form)
    assert resp.status_code == 200
    assert "Payment term must be a whole number" in resp.get_data(as_text=True)
    with app.app_context():
        row = db.session.get(Vendor, vid)
        assert row.PaymentTermDays == 30
        assert row.VendorName != "Renamed"


def test_editing_invoice_terms_recalculates(app, admin_client, monkeypatch):
    from vim.extraction import json_store
    from vim_database.database import db
    from vim_database.models import Invoice

    monkeypatch.setattr(json_store, "load_all", lambda: [])
    monkeypatch.setattr(json_store, "save_all", lambda records: None)

    with app.app_context():
        v = f.vendor(term_days=30)
        inv = f.invoice(v, received=date(2026, 12, 1), calculated=date(2026, 12, 31))
        inv.PaymentTermDays, inv.PaymentTermSource = 30, "vendor"
        db.session.commit()
        iid = inv.InvoiceID

    resp = admin_client.post(f"/api/validation/edit_invoice/{iid}", json={"payment_terms": "Net 15"})
    assert resp.status_code == 200

    with app.app_context():
        row = db.session.get(Invoice, iid)
        assert row.PaymentTermSource == "invoice"
        assert row.CalculatedDueDate == date(2026, 12, 16)


def test_vendor_term_change_only_affects_new_invoices(ctx):
    from vim.extraction.load import insert_record
    from vim_database.database import db

    v = f.vendor(term_days=30)

    def insert(stored):
        f.receipt(stored, datetime(2026, 12, 1, 9, 0))
        inv = insert_record({
            "file_name": "invoice.pdf",
            "file_path": str(Path("uploads/invoices") / stored),
            "invoice_number": stored,
            "invoice_date": "2026-11-28",
            "total_due": 100,
            "currency": "INR",
            "vendor_name": v.VendorName,
            "vendor_id": v.VendorID,
        })
        db.session.commit()
        return inv

    old = insert("old_invoice.pdf")
    assert old.CalculatedDueDate == date(2026, 12, 31)

    v.PaymentTermDays = 60
    db.session.commit()
    db.session.refresh(old)
    assert old.CalculatedDueDate == date(2026, 12, 31)

    new = insert("new_invoice.pdf")
    assert new.CalculatedDueDate == date(2027, 1, 30)
