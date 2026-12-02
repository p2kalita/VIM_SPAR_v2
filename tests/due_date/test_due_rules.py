"""Tasks 2.1-2.4: payment term parsing, resolution and due-date arithmetic."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from vim.extraction.due_date import (
    apply_due_date,
    calculate_due,
    gmail_ms_to_ist,
    graph_iso_to_ist,
    parse_terms,
    resolve_terms,
)


@pytest.mark.parametrize("text, days", [
    ("net 30", 30),
    ("Net 30", 30),
    ("NET30", 30),
    ("30 Days", 30),
    ("30 day", 30),
    ("Net 30 days", 30),
    ("N30", 30),
    ("2/10 Net 30", 30),
    ("2/10, net 45", 45),
    ("Net 0", 0),
    ("Due on receipt", 0),
    ("Due upon receipt", 0),
    ("Immediate", 0),
    ("  net   15. ", 15),
])
def test_readable_terms(text, days):
    assert parse_terms(text) == days


@pytest.mark.parametrize("text", [
    None, "", "   ",
    "Net 30 EOM",
    "30 days end of month",
    "As per agreement",
    "Net 999",
    "Payment within 30 days of delivery",
])
def test_unreadable_terms(text):
    assert parse_terms(text) is None


def test_printed_terms_win_over_vendor():
    assert resolve_terms("Net 45", 60) == (45, "invoice")


def test_no_printed_terms_uses_vendor():
    assert resolve_terms(None, 60) == (60, "vendor")


def test_unreadable_printed_terms_use_vendor():
    assert resolve_terms("As per agreement", 60) == (60, "vendor")


def test_no_vendor_term_uses_default():
    assert resolve_terms(None, None) == (30, "default")


def test_vendor_zero_is_a_real_term():
    assert resolve_terms(None, 0) == (0, "vendor")


def test_calculated_due_examples():
    assert calculate_due(date(2026, 12, 1), 30) == date(2026, 12, 31)
    assert calculate_due(date(2026, 12, 1), 0) == date(2026, 12, 1)
    assert calculate_due(None, 30) is None


def test_gmail_ms_crosses_midnight_into_ist():
    utc = datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc)
    ist = gmail_ms_to_ist(int(utc.timestamp() * 1000))
    assert ist == datetime(2026, 12, 1, 1, 30)
    assert ist.date() == date(2026, 12, 1)


def test_gmail_ms_missing():
    assert gmail_ms_to_ist(None) is None
    assert gmail_ms_to_ist("0") is None


@pytest.mark.parametrize("value", [
    "2026-11-30T20:00:00Z",
    "2026-11-30T20:00:00.1234567Z",
    "2026-11-30T20:00:00+00:00",
    "2026-11-30T20:00:00",
])
def test_graph_iso_crosses_midnight_into_ist(value):
    ist = graph_iso_to_ist(value)
    assert ist.replace(microsecond=0) == datetime(2026, 12, 1, 1, 30)
    assert ist.tzinfo is None
    assert ist.date() == date(2026, 12, 1)


@pytest.mark.parametrize("value", [None, "", "not a date"])
def test_graph_iso_missing_or_bad(value):
    assert graph_iso_to_ist(value) is None


class _Row:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def test_apply_due_date_sets_fields():
    from vim_database.models import Invoice, Vendor

    inv = Invoice(PaymentTerms=None, ReceivedDate=date(2026, 12, 1))
    apply_due_date(inv, Vendor(PaymentTermDays=45))
    assert inv.PaymentTermDays == 45
    assert inv.PaymentTermSource == "vendor"
    assert inv.CalculatedDueDate == date(2027, 1, 15)


def test_apply_due_date_without_received_date():
    from vim_database.models import Invoice, Vendor

    inv = Invoice(PaymentTerms="Net 30", ReceivedDate=None)
    apply_due_date(inv, Vendor(PaymentTermDays=60))
    assert inv.PaymentTermDays == 30
    assert inv.PaymentTermSource == "invoice"
    assert inv.CalculatedDueDate is None
