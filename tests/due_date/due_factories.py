"""Row builders for due-date tests. Call inside an app context."""

from __future__ import annotations

import itertools
from datetime import date

_seq = itertools.count(1)


def vendor(*, name=None, term_days=30):
    from vim_database.database import db
    from vim_database.models import Vendor

    n = next(_seq)
    v = Vendor(
        VendorName=name or f"Vendor {n}",
        GSTNumber=f"GST{n}",
        Email=f"v{n}@vendor.test",
        Status=1,
        PaymentTermDays=term_days,
    )
    db.session.add(v)
    db.session.commit()
    return v


def purchase_order(v, number=None):
    from vim_database.database import db
    from vim_database.models import PurchaseOrder

    po = PurchaseOrder(
        PONumber=number or f"PO-{next(_seq)}",
        VendorID=v.VendorID,
        PODate=date(2026, 1, 1),
        TotalAmount=0,
        Status="Open",
    )
    db.session.add(po)
    db.session.commit()
    return po


def invoice(v, *, due=date(1970, 1, 1), terms=None, status="Pending Approval",
            received=None, calculated=None, amount=100):
    from vim_database.database import db
    from vim_database.models import Invoice

    po = purchase_order(v)
    inv = Invoice(
        InvoiceNumber=f"INV-{next(_seq)}",
        InvoiceDate=date(2026, 11, 1),
        VendorID=v.VendorID,
        PONumber=po.PONumber,
        InvoiceAmount=amount,
        Currency="INR",
        DueDate=due,
        InvoiceStatus=status,
        PaymentTerms=terms,
        ReceivedDate=received,
        CalculatedDueDate=calculated,
    )
    db.session.add(inv)
    db.session.commit()
    return inv


def receipt(stored_name, received_at, *, source="gmail", message_id=None):
    from vim_database.database import db
    from vim_database.models import DocumentReceipt

    row = DocumentReceipt(
        StoredFileName=stored_name,
        ReceivedAt=received_at,
        Source=source,
        GmailMessageId=message_id,
    )
    db.session.add(row)
    db.session.commit()
    return row
