"""Tasks 7.1-7.3: printed due date minus invoice date as the first term source."""

from __future__ import annotations

from datetime import date, datetime

import pytest

import due_factories as f
from vim.extraction.due_date import apply_due_date, resolve_terms, terms_from_dates

NO_DATE = date(1970, 1, 1)


# ---------------------------------------------------------------- 7.1 rules
def test_printed_dates_win_over_printed_terms():
    from vim_database.models import Invoice, Vendor

    inv = Invoice(InvoiceDate=date(2026, 11, 1), DueDate=date(2026, 12, 15),
                  PaymentTerms="Net 30", ReceivedDate=date(2026, 11, 20))
    apply_due_date(inv, Vendor(PaymentTermDays=60))
    assert (inv.PaymentTermDays, inv.PaymentTermSource) == (44, "dates")
    assert inv.CalculatedDueDate == date(2027, 1, 3)


def test_printed_dates_without_terms_text():
    assert resolve_terms(None, 60, date(2026, 11, 1), date(2026, 12, 1)) == (30, "dates")


def test_due_on_invoice_date_is_zero_days():
    assert terms_from_dates(date(2026, 11, 1), date(2026, 11, 1)) == 0
    assert resolve_terms(None, 60, date(2026, 11, 1), date(2026, 11, 1)) == (0, "dates")


def test_missing_due_date_falls_to_printed_terms():
    assert resolve_terms("Net 45", 60, date(2026, 11, 1), NO_DATE) == (45, "invoice")
    assert resolve_terms("Net 45", 60, date(2026, 11, 1), None) == (45, "invoice")


def test_missing_invoice_date_falls_through():
    assert resolve_terms(None, 60, NO_DATE, date(2026, 12, 1)) == (60, "vendor")


def test_due_before_invoice_date_is_unusable():
    assert terms_from_dates(date(2026, 11, 1), date(2026, 10, 1)) is None
    assert resolve_terms("Net 45", 60, date(2026, 11, 1), date(2026, 10, 1)) == (45, "invoice")


def test_gap_over_a_year_is_unusable():
    assert terms_from_dates(date(2026, 11, 1), date(2027, 12, 1)) is None
    assert resolve_terms(None, 60, date(2026, 11, 1), date(2027, 12, 1)) == (60, "vendor")


def test_exactly_365_days_is_usable():
    assert terms_from_dates(date(2026, 1, 1), date(2027, 1, 1)) == 365


def test_old_call_shape_still_works():
    assert resolve_terms("Net 45", 60) == (45, "invoice")
    assert resolve_terms(None, None) == (30, "default")


# ---------------------------------------------------------------- 7.2 edit API
def test_editing_printed_due_date_recalculates(app, admin_client, monkeypatch):
    from vim.extraction import json_store
    from vim_database.database import db
    from vim_database.models import Invoice

    monkeypatch.setattr(json_store, "load_all", lambda: [])
    monkeypatch.setattr(json_store, "save_all", lambda records: None)

    with app.app_context():
        inv = f.invoice(f.vendor(term_days=30), received=date(2026, 11, 20))
        apply_due_date(inv)
        db.session.commit()
        assert inv.PaymentTermSource == "vendor"
        iid = inv.InvoiceID

    resp = admin_client.post(f"/api/validation/edit_invoice/{iid}", json={"due_date": "2026-11-21"})
    assert resp.status_code == 200

    with app.app_context():
        row = db.session.get(Invoice, iid)
        assert row.PaymentTermSource == "dates"
        assert row.PaymentTermDays == 20
        assert row.CalculatedDueDate == date(2026, 12, 10)


# ---------------------------------------------------------------- 7.3 dashboard
@pytest.fixture
def frozen_dashboard_now(monkeypatch):
    import vim.dashboard.service as svc

    monkeypatch.setattr(svc, "get_ist_now", lambda: datetime(2026, 12, 18, 11, 0))


def _row(inv):
    from vim.dashboard.service import get_dashboard_metrics

    m = get_dashboard_metrics()
    rows = m["due_rows"]
    return next(r for r in rows if r["invoice_id"] == inv.InvoiceID)


def test_dates_source_label_and_lag_flag(ctx, frozen_dashboard_now):
    from vim_database.database import db

    inv = f.invoice(f.vendor(), due=date(2026, 12, 1), received=date(2026, 11, 20))
    apply_due_date(inv)                      # invoice date 01-Nov -> 30 days from dates
    db.session.commit()
    assert inv.CalculatedDueDate == date(2026, 12, 20)

    row = _row(inv)
    assert row["term_label"] == "invoice dates · 30d"
    assert row["mismatch"]["label"] == "received 19 days after invoice date"


def test_dates_source_received_before_invoice_date(ctx, frozen_dashboard_now):
    from vim_database.database import db

    inv = f.invoice(f.vendor(), due=date(2026, 12, 1), received=date(2026, 10, 31))
    apply_due_date(inv)
    db.session.commit()
    assert _row(inv)["mismatch"]["label"] == "received 1 day before invoice date"


def test_other_sources_keep_printed_wording(ctx, frozen_dashboard_now):
    from vim_database.database import db

    inv = f.invoice(f.vendor(), due=date(2026, 12, 13), received=date(2026, 11, 12),
                    calculated=date(2026, 12, 19))
    inv.PaymentTermSource, inv.PaymentTermDays = "vendor", 37
    db.session.commit()
    assert _row(inv)["mismatch"]["label"] == "6 days later than printed"
