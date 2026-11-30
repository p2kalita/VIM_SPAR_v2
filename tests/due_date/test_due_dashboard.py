"""Tasks 6.1-6.3: dashboard urgency and display use the calculated due date."""

from __future__ import annotations

from datetime import date, datetime

import pytest

import due_factories as f

TODAY = datetime(2026, 12, 10, 11, 0)


@pytest.fixture(autouse=True)
def frozen_dashboard_now(monkeypatch):
    import vim.dashboard.service as svc

    monkeypatch.setattr(svc, "get_ist_now", lambda: TODAY)


def _metrics(view="all"):
    from vim.dashboard.service import get_dashboard_metrics

    return get_dashboard_metrics(view=view)


def _row(metrics, inv):
    return next(r for r in metrics["due_rows"] if r["invoice_id"] == inv.InvoiceID)


# ---------------------------------------------------------------- 6.1
def test_not_overdue_when_only_printed_date_has_passed(ctx):
    inv = f.invoice(f.vendor(), due=date(2026, 12, 5), received=date(2026, 12, 1),
                    calculated=date(2026, 12, 31))
    m = _metrics()
    assert m["kpis"]["overdue"] == 0
    row = _row(m, inv)
    assert row["bucket"] == "upcoming"
    assert row["when"] == "in 21 days"
    assert _metrics("overdue")["filtered_count"] == 0


def test_due_within_week_by_calculated_date(ctx):
    inv = f.invoice(f.vendor(), due=date(2027, 1, 30), received=date(2026, 11, 14),
                    calculated=date(2026, 12, 14))
    m = _metrics()
    row = _row(m, inv)
    assert row["when"] == "in 4 days"
    assert row["bucket"] == "upcoming"
    assert m["kpis"]["due_this_week"] == 1


def test_falls_back_to_printed_date_without_calculated(ctx):
    inv = f.invoice(f.vendor(), due=date(2026, 12, 1), amount=250)
    m = _metrics()
    assert m["kpis"]["overdue"] == 1
    assert m["kpis"]["overdue_value"] == 250.0
    row = _row(m, inv)
    assert row["calculated_due"] is None
    assert row["printed_due"] == "01-Dec-2026"
    assert row["bucket"] == "overdue"
    assert row["days_overdue"] == 9
    assert _metrics("overdue")["filtered_count"] == 1


def test_invoice_with_neither_date_is_ignored(ctx):
    f.invoice(f.vendor())
    m = _metrics()
    assert m["kpis"]["overdue"] == 0
    assert m["due_rows"] == []
    assert m["kpis"]["missing_due_date"] == 1


def test_closed_invoices_not_overdue(ctx):
    f.invoice(f.vendor(), status="Rejected", received=date(2026, 11, 1),
              calculated=date(2026, 12, 1))
    assert _metrics()["kpis"]["overdue"] == 0


# ---------------------------------------------------------------- 6.2
def test_row_mismatch_later(ctx):
    inv = f.invoice(f.vendor(), due=date(2026, 12, 5), terms="Net 30",
                    received=date(2026, 11, 12), calculated=date(2026, 12, 12))
    inv.PaymentTermSource, inv.PaymentTermDays = "invoice", 30
    from vim_database.database import db
    db.session.commit()

    row = _row(_metrics(), inv)
    assert row["calculated_due"] == "12-Dec-2026"
    assert row["printed_due"] == "05-Dec-2026"
    assert row["term_label"] == "invoice terms · Net 30"
    assert row["mismatch"] == {"days": 7, "direction": "later", "label": "7 days later than printed"}


def test_row_dates_match_no_flag(ctx):
    inv = f.invoice(f.vendor(), due=date(2026, 12, 12), received=date(2026, 11, 12),
                    calculated=date(2026, 12, 12))
    assert _row(_metrics(), inv)["mismatch"] is None


def test_row_no_printed_date(ctx):
    inv = f.invoice(f.vendor(), received=date(2026, 11, 12), calculated=date(2026, 12, 12))
    inv.PaymentTermSource, inv.PaymentTermDays = "default", 30
    from vim_database.database import db
    db.session.commit()

    row = _row(_metrics(), inv)
    assert row["printed_due"] is None
    assert row["mismatch"] is None
    assert row["term_label"] == "default · 30d"


def test_row_mismatch_earlier_singular(ctx):
    inv = f.invoice(f.vendor(), due=date(2026, 12, 13), received=date(2026, 11, 12),
                    calculated=date(2026, 12, 12))
    assert _row(_metrics(), inv)["mismatch"]["label"] == "1 day earlier than printed"


# ---------------------------------------------------------------- 6.3
def test_rendered_panel_shows_both_dates_and_flag(app, admin_client):
    from vim_database.database import db

    with app.app_context():
        v = f.vendor(name="Acme Supplies")
        inv = f.invoice(v, due=date(2026, 12, 5), terms="Net 30",
                        received=date(2026, 11, 12), calculated=date(2026, 12, 12))
        inv.PaymentTermSource, inv.PaymentTermDays = "invoice", 30
        f.invoice(v, received=date(2026, 11, 13), calculated=date(2026, 12, 13))
        db.session.commit()

    html = admin_client.get("/admin/dashboard").get_data(as_text=True)
    assert "Due 12-Dec-2026" in html
    assert "printed 05-Dec-2026" in html
    assert "7 days later than printed" in html
    assert "not on invoice" in html
    assert "email received date + payment terms" in html
