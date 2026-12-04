"""Tasks 1.1-1.3: resolving held documents."""

from __future__ import annotations

import importlib
from datetime import date, datetime

import pytest

from vim.extraction import resolve as r
from vim.extraction import service

VENDOR, MISSING, NOT_INVOICE = "vendor_not_registered", "incomplete_header", "not_invoice"


def _row(rejection_id):
    from vim_database.database import db
    from vim_database.models import RejectedDocument

    return db.session.get(RejectedDocument, rejection_id, populate_existing=True)


def _vendors():
    from vim_database.models import Vendor

    return [v.VendorName for v in Vendor.query.order_by(Vendor.VendorID)]


def _invoices():
    from vim_database.models import Invoice

    return Invoice.query.all()


def _add_vendor(name):
    from vim_database.database import db
    from vim_database.models import Vendor

    db.session.add(Vendor(VendorName=name, GSTNumber="", Email="", Status=1))
    db.session.commit()


def _extracts(monkeypatch, **fields):
    """Replace AI extraction with a fixed result."""
    def extract(path, raw_text=None):
        return {"file_path": path, "invoice_number": "BOS-1", "total_due": 5.0,
                "currency": "USD", "line_items": [], **fields}
    monkeypatch.setattr(service, "extract_from_file", extract)


# --------------------------------------------------------------------------
# Continue with a vendor
# --------------------------------------------------------------------------
def test_register_extracted_vendor(ctx, held, validated):
    rid = held(VENDOR)
    out = r.resolve(rid, "vendor", "K-PowerNet LLC", user_id=7)
    assert out.level == "success" and validated == [out.invoice_id]
    assert _vendors() == ["K-PowerNet LLC"]
    assert _invoices()[0].vendor.VendorName == "K-PowerNet LLC"
    assert (_row(rid).Decision, _row(rid).DecidedByUserID) == ("proceeded", 7)


def test_choose_existing_vendor(ctx, held, validated):
    _add_vendor("K-PowerNet LLC")
    out = r.resolve(held(VENDOR, vendor="K Powernett"), "vendor", "k-powernet llc")
    assert out.invoice_id and _vendors() == ["K-PowerNet LLC"]


def test_missing_vendor_name_entered(ctx, held, validated):
    from vim.extraction.json_store import find_by_stored_name

    out = r.resolve(held(MISSING, vendor=None), "vendor", "New Vendor")
    assert out.invoice_id and _vendors() == ["New Vendor"]
    assert find_by_stored_name("stored_1.jpeg")["status"] == "success"


def test_empty_vendor_name_refused(ctx, held, validated):
    rid = held(VENDOR)
    assert r.resolve(rid, "vendor", "   ").level == "danger"
    assert _row(rid).Decision == "pending" and _vendors() == []


def test_approve_without_vendor_name_uses_extracted_name(ctx, held):
    held(VENDOR)
    record = service.persist_approved_vendor("stored_1.jpeg", "1.jpeg", skip_invoice_check=True)
    assert record["invoice_id"] and _vendors() == ["K-PowerNet LLC"]


# --------------------------------------------------------------------------
# Process as an invoice anyway
# --------------------------------------------------------------------------
def test_process_bill_of_supply(ctx, held, validated, monkeypatch):
    _add_vendor("Known Vendor")
    _extracts(monkeypatch, vendor_name="Known Vendor")
    rid = held(NOT_INVOICE, vendor=None)
    out = r.resolve(rid, "process", user_id=7)
    assert validated == [out.invoice_id]
    assert (_row(rid).Decision, _row(rid).DecidedByUserID) == ("proceeded", 7)


def test_process_with_unregistered_vendor_then_continue(ctx, held, validated, monkeypatch):
    _extracts(monkeypatch, vendor_name="Unknown Co")
    rid = held(NOT_INVOICE, vendor=None)
    out = r.resolve(rid, "process")
    assert out.invoice_id is None and _vendors() == []
    assert r.continue_action(_row(rid)) == "vendor"
    assert r.resolve(rid, "vendor", "Unknown Co").invoice_id


# --------------------------------------------------------------------------
# Continue to validation
# --------------------------------------------------------------------------
def test_received_date_is_kept(ctx, held, validated):
    from vim.extraction.receipts import record_receipts

    rid = held(VENDOR)
    record_receipts(["stored_1.jpeg"], source="onedrive", received_at=datetime(2025, 12, 4, 10))
    r.resolve(rid, "vendor", "K-PowerNet LLC")
    invoice = _invoices()[0]
    assert (invoice.ReceivedDate, invoice.ReceivedSource) == (date(2025, 12, 4), "onedrive")


def test_validation_failure_keeps_invoice(ctx, held, monkeypatch):
    def fail(invoice_ids=None):
        raise RuntimeError("rules missing")

    module = importlib.import_module("vim.validation_setup.validation.run_validation")
    monkeypatch.setattr(module, "run_validation", fail)
    out = r.resolve(held(VENDOR), "vendor", "K-PowerNet LLC")
    assert out.invoice_id and "validation failed" in out.message and len(_invoices()) == 1


# --------------------------------------------------------------------------
# Stop, once only, failures
# --------------------------------------------------------------------------
@pytest.mark.parametrize("reason", [VENDOR, MISSING, NOT_INVOICE])
def test_stop(ctx, held, validated, reason):
    rid = held(reason)
    r.resolve(rid, "stop", user_id=7)
    assert _row(rid).Decision == "stopped"
    assert _invoices() == [] and _vendors() == []


def test_second_action_refused(ctx, held, validated):
    rid = held(VENDOR)
    r.resolve(rid, "vendor", "K-PowerNet LLC")
    assert "already been decided" in r.resolve(rid, "stop").message
    assert _row(rid).Decision == "proceeded" and len(_invoices()) == 1


def test_request_while_running_refused(ctx, held, validated, monkeypatch):
    rid = held(NOT_INVOICE)
    seen = []

    def process(path, name, skip_invoice_check):
        seen.append(r.resolve(rid, "process").message)
        seen.append(r.is_open(_row(rid)))
        return {"status": "extraction_failed", "_extraction_error": "x"}

    monkeypatch.setattr(service, "process_saved_file", process)
    r.resolve(rid, "process")
    assert seen == ["This document is already being processed.", False]
    assert r.is_open(_row(rid))


def test_wrong_action_refused(ctx, held, validated):
    rid = held(NOT_INVOICE)
    assert "does not apply" in r.resolve(rid, "vendor", "Any").message
    assert _row(rid).Decision == "pending"


def test_extraction_failure_stays_pending(ctx, held, validated, monkeypatch):
    _extracts(monkeypatch, _extraction_error="AI service unavailable")
    rid = held(NOT_INVOICE)
    out = r.resolve(rid, "process")
    assert "AI service unavailable" in out.message and _row(rid).Decision == "pending"
    _add_vendor("Known Vendor")
    _extracts(monkeypatch, vendor_name="Known Vendor")
    assert r.resolve(rid, "process").invoice_id


def test_exception_stays_pending(ctx, held, validated, monkeypatch):
    def fail(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(service, "process_saved_file", fail)
    rid = held(NOT_INVOICE)
    assert "boom" in r.resolve(rid, "process").message
    assert r.is_open(_row(rid))


@pytest.mark.parametrize("lost", ["uploads/stored_1.jpeg", "enriched.json"])
def test_missing_data_asks_for_new_upload(ctx, held, validated, tmp_path, lost):
    rid = held(VENDOR)
    (tmp_path / lost).unlink()
    assert "Upload it again" in r.resolve(rid, "vendor", "K-PowerNet LLC").message
    assert _row(rid).Decision == "pending"
