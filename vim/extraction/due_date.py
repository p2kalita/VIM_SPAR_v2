"""
Calculated due date: Received Date + payment term days.

Term days come from, in order: the printed due date minus the printed invoice
date (when both are usable), the payment terms printed on the invoice (when
they read as a number of days), the vendor master, then DEFAULT_TERM_DAYS.
The printed Invoice.DueDate is never touched here.

Pure rules plus one ORM helper; no queries. See
openspec/changes/add-calculated-due-date/specs/invoice-due-date/spec.md.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from vim.timezone import IST

DEFAULT_TERM_DAYS = 30
MIN_TERM_DAYS = 0
MAX_TERM_DAYS = 365

# Missing printed dates are stored as 1970-01-01; anything earlier is not real.
_MIN_REAL_DATE = date(2000, 1, 1)

SOURCE_DATES = "dates"
SOURCE_INVOICE = "invoice"
SOURCE_VENDOR = "vendor"
SOURCE_DEFAULT = "default"

_EOM = re.compile(r"\beom\b|end\s+of\s+(the\s+)?month", re.I)
_IMMEDIATE = re.compile(r"^\s*(due\s+(on|upon)\s+receipt|immediate(ly)?)\s*\.?\s*$", re.I)

# Each pattern must match the whole (stripped) text; group "days" holds N.
_DAY_PATTERNS = [
    re.compile(r"^\d{1,2}\s*/\s*\d{1,3}\s*,?\s*net\s*(?P<days>\d{1,3})(\s*days?)?$", re.I),  # 2/10 Net 30
    re.compile(r"^net\s*(?P<days>\d{1,3})(\s*days?)?$", re.I),                              # Net 30 / Net 30 days
    re.compile(r"^(?P<days>\d{1,3})\s*days?$", re.I),                                       # 30 days
    re.compile(r"^n\s*(?P<days>\d{1,3})$", re.I),                                           # N30
]


def parse_terms(text) -> int | None:
    """Read printed payment terms as days, or None when they cannot be read."""
    if text is None:
        return None
    cleaned = " ".join(str(text).split()).strip().rstrip(".")
    if not cleaned or _EOM.search(cleaned):
        return None
    if _IMMEDIATE.match(cleaned):
        return 0
    for pattern in _DAY_PATTERNS:
        m = pattern.match(cleaned)
        if m:
            days = int(m.group("days"))
            return days if MIN_TERM_DAYS <= days <= MAX_TERM_DAYS else None
    return None


def terms_from_dates(invoice_date, due_date) -> int | None:
    """Printed due date minus printed invoice date, or None when unusable."""
    if not invoice_date or not due_date:
        return None
    if invoice_date < _MIN_REAL_DATE or due_date < _MIN_REAL_DATE:
        return None
    days = (due_date - invoice_date).days
    return days if MIN_TERM_DAYS <= days <= MAX_TERM_DAYS else None


def resolve_terms(printed_text, vendor_days, invoice_date=None, due_date=None) -> tuple[int, str]:
    """Term days and their source: dates, invoice, vendor or default."""
    days = terms_from_dates(invoice_date, due_date)
    if days is not None:
        return days, SOURCE_DATES
    days = parse_terms(printed_text)
    if days is not None:
        return days, SOURCE_INVOICE
    if vendor_days is not None:
        return int(vendor_days), SOURCE_VENDOR
    return DEFAULT_TERM_DAYS, SOURCE_DEFAULT


def calculate_due(received: date | None, days: int) -> date | None:
    if received is None:
        return None
    return received + timedelta(days=days)


def gmail_ms_to_ist(ms) -> datetime | None:
    """Gmail internalDate (UTC epoch milliseconds) to a naive IST datetime."""
    if ms in (None, "", 0, "0"):
        return None
    utc = datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc)
    return utc.astimezone(IST).replace(tzinfo=None)


def graph_iso_to_ist(value) -> datetime | None:
    """Microsoft Graph receivedDateTime (ISO-8601, UTC) to a naive IST datetime.

    Accepts '2026-11-30T20:00:00Z', fractional seconds and '+00:00' offsets.
    A value without an offset is read as UTC. Empty or unparseable -> None.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(IST).replace(tzinfo=None)


def apply_due_date(invoice, vendor=None) -> None:
    """Set term days, term source and calculated due date on an Invoice row."""
    if vendor is None:
        vendor = getattr(invoice, "vendor", None)
    vendor_days = getattr(vendor, "PaymentTermDays", None) if vendor is not None else None
    days, source = resolve_terms(
        invoice.PaymentTerms, vendor_days, invoice.InvoiceDate, invoice.DueDate
    )
    invoice.PaymentTermDays = days
    invoice.PaymentTermSource = source
    invoice.CalculatedDueDate = calculate_due(invoice.ReceivedDate, days)
