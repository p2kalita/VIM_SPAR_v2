"""Tasks 9.3-9.4: one Due dates window listing every open invoice with a due date."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

import due_factories as f

TODAY = datetime(2026, 12, 10, 11, 0)
D = TODAY.date()


@pytest.fixture(autouse=True)
def frozen_dashboard_now(monkeypatch):
    import vim.dashboard.service as svc

    monkeypatch.setattr(svc, "get_ist_now", lambda: TODAY)


def _metrics(view="all", vendor_id=None):
    from vim.dashboard.service import get_dashboard_metrics

    return get_dashboard_metrics(view=view, vendor_id=vendor_id)


def _due_in(v, days, amount=100, **kw):
    """An open invoice whose calculated due date is `days` from today (negative = overdue)."""
    due = D + timedelta(days=days)
    return f.invoice(v, received=due - timedelta(days=30), calculated=due, amount=amount, **kw)


# ---------------------------------------------------------------- 9.3 service
def test_every_invoice_listed(ctx):
    v = f.vendor()
    for i in range(45):                       # beyond the old 40-row cap
        _due_in(v, i - 20)
    assert len(_metrics()["due_rows"]) == 45


def test_earliest_first_with_states(ctx):
    v = f.vendor()
    later = _due_in(v, 51)
    soon = _due_in(v, 4)
    today = _due_in(v, 0)
    late = _due_in(v, -9)
    rows = _metrics()["due_rows"]
    assert [r["invoice_id"] for r in rows] == [
        late.InvoiceID, today.InvoiceID, soon.InvoiceID, later.InvoiceID,
    ]
    assert [r["when"] for r in rows] == ["9 days overdue", "Due today", "in 4 days", "in 51 days"]


def test_heading_counts(ctx):
    v = f.vendor()
    _due_in(v, -1, amount=1000)
    _due_in(v, -20, amount=1200)
    _due_in(v, -45, amount=2000)
    _due_in(v, 2)
    _due_in(v, 7)                             # day 7 still counts as "within 7 days"
    for days in range(8, 17):                 # 9 later
        _due_in(v, days)
    summary = _metrics()["due_summary"]
    assert summary["overdue"] == 3
    assert summary["overdue_value"] == 4200.0
    assert summary["due_week"] == 2
    assert summary["later"] == 9
    assert summary["total"] == 14


def test_age_bands(ctx):
    v = f.vendor()
    for days in (5, 40, 75, 120):
        _due_in(v, -days)
    _due_in(v, 3)                             # not overdue: not in any band
    bands = {b["label"]: b["count"] for b in _metrics()["due_summary"]["bands"]}
    assert bands == {"1-30": 1, "31-60": 1, "61-90": 1, "90+": 1}


def test_band_edges(ctx):
    v = f.vendor()
    for days in (30, 31, 60, 61, 90, 91):
        _due_in(v, -days)
    bands = {b["label"]: b["count"] for b in _metrics()["due_summary"]["bands"]}
    assert bands == {"1-30": 1, "31-60": 2, "61-90": 2, "90+": 1}


def test_closed_and_undated_excluded(ctx):
    v = f.vendor()
    _due_in(v, -30, status="Rejected")
    f.invoice(v)                              # no calculated date, printed date is the placeholder
    m = _metrics()
    assert m["due_rows"] == []
    assert m["due_summary"]["total"] == 0


def test_filter_respected(ctx):
    a, b = f.vendor(), f.vendor()
    mine = _due_in(a, -10)
    _due_in(b, -12)
    m = _metrics(view="vendor", vendor_id=a.VendorID)
    assert [r["invoice_id"] for r in m["due_rows"]] == [mine.InvoiceID]
    assert m["due_summary"]["overdue"] == 1


def test_overdue_kpi_matches_window(ctx):
    v = f.vendor()
    for days in (-3, -8, 2, 20):
        _due_in(v, days)
    m = _metrics()
    assert m["kpis"]["overdue"] == m["due_summary"]["overdue"] == 2


# ---------------------------------------------------------------- 9.4 template
def _panel(html):
    start = html.index('id="due-window"')
    return html[start:html.index("</section>", start)]


def test_rendered_window_has_overdue_and_upcoming(app, admin_client):
    with app.app_context():
        v = f.vendor(name="Late Supplies")
        late = _due_in(v, -12, amount=1500).InvoiceNumber
        soon = _due_in(v, 4).InvoiceNumber
    html = admin_client.get("/admin/dashboard").get_data(as_text=True)
    panel = _panel(html)
    assert ">Due dates<" in panel
    assert late in panel and "12 days overdue" in panel
    assert soon in panel and "in 4 days" in panel
    assert "1 overdue" in panel and "1,500.00" in panel
    assert "1 due in 7 days" in panel
    assert "1-30" in panel
    assert "Due soon" not in html
    assert panel.index(late) < panel.index(soon)


def test_rendered_window_empty(app, admin_client):
    html = admin_client.get("/admin/dashboard").get_data(as_text=True)
    assert "No due dates to show in this filter." in _panel(html)
