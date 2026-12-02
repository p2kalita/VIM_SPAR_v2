"""Task 6.2: the Outlook fallback only links documents received from Outlook."""

from __future__ import annotations

from datetime import timedelta

import pytest

import outlook_tracking_factories as f
from vim.outlook_tracking import reconciler as r
from vim.outlook_tracking.models import OutlookIngestedAttachment


@pytest.fixture
def jobs(monkeypatch):
    """No job is in memory: every email goes to the fallback."""
    from vim.extraction import jobs as real_jobs

    monkeypatch.setattr(real_jobs, "get_job", lambda job_id: None)


def _rows(msg):
    return OutlookIngestedAttachment.query.filter_by(IngestID=msg.IngestID).all()


def test_gmail_copy_is_not_claimed(ctx, jobs):
    """Same file name via Gmail and Outlook; only the Gmail copy reached the DB."""
    msg = f.message(names=("invoice_123.pdf",), job_id="gone")
    f.invoice(storage_path="uploads/invoices/g1_invoice_123.pdf", file_name="invoice_123.pdf",
              uploaded=msg.CreatedDate + timedelta(minutes=1), source="gmail")
    assert r.reconcile_message(msg) == "waiting"
    assert _rows(msg) == []


def test_manual_upload_is_not_claimed(ctx, jobs):
    msg = f.message(names=("invoice_123.pdf",), job_id="gone")
    f.rejection(stored_name="up1_invoice_123.pdf", file_name="invoice_123.pdf",
                created=msg.CreatedDate, source="upload")
    assert r.reconcile_message(msg) == "waiting"
    assert _rows(msg) == []


def test_document_without_receipt_is_not_claimed(ctx, jobs):
    msg = f.message(names=("invoice.pdf",), job_id="gone")
    f.rejection(stored_name="nr_invoice.pdf", created=msg.CreatedDate, source=None)
    assert r.reconcile_message(msg) == "waiting"


def test_outlook_copy_linked_next_to_gmail_copy(ctx, jobs):
    """A Gmail and an Outlook document share the name: the Outlook one is unique."""
    msg = f.message(names=("invoice_123.pdf",), job_id="gone")
    f.invoice(storage_path="uploads/invoices/g2_invoice_123.pdf", file_name="invoice_123.pdf",
              uploaded=msg.CreatedDate, source="gmail")
    inv = f.invoice(storage_path="uploads/invoices/o2_invoice_123.pdf", file_name="invoice_123.pdf",
                    uploaded=msg.CreatedDate, source="outlook")
    assert r.reconcile_message(msg) == "linked"
    (row,) = _rows(msg)
    assert (row.StoredFileName, row.CapturedInvoiceID) == ("o2_invoice_123.pdf", inv.InvoiceID)


def test_two_outlook_candidates_not_linked(ctx, jobs):
    msg = f.message(names=("invoice.pdf",), job_id="gone")
    f.rejection(stored_name="o3_invoice.pdf", created=msg.CreatedDate)
    f.rejection(stored_name="o4_invoice.pdf", created=msg.CreatedDate)
    assert r.reconcile_message(msg) == "waiting"
    assert _rows(msg) == []


def test_single_outlook_match_linked(ctx, jobs):
    msg = f.message(names=("invoice.pdf",), job_id="gone")
    rej = f.rejection(stored_name="o5_invoice.pdf", created=msg.CreatedDate)
    assert r.reconcile_message(msg) == "linked"
    (row,) = _rows(msg)
    assert row.StoredFileName == rej.StoredFileName and row.LinkMethod == "fallback"


def test_gmail_tracking_claims_do_not_change_outlook_linking(ctx, jobs):
    """Outlook tracking never writes or reads Gmail tracking rows."""
    from vim.gmail_tracking.models import GmailIngestedAttachment

    msg = f.message(names=("invoice.pdf",), job_id="gone")
    f.rejection(stored_name="o6_invoice.pdf", created=msg.CreatedDate)
    r.reconcile_message(msg)
    assert GmailIngestedAttachment.query.count() == 0
