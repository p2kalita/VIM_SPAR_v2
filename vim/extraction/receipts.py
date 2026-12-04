"""
When each staged file reached us (Gmail, Outlook or OneDrive arrival, or manual upload).

Written right after staging and before the extraction job starts, so the
invoice row created later - immediately, after a vendor hold, or on
re-extraction - always finds it by stored file name.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from vim.timezone import get_ist_now
from vim_logger import get_logger

logger = get_logger("vim.extraction.receipts")

SOURCE_GMAIL = "gmail"
SOURCE_OUTLOOK = "outlook"
SOURCE_ONEDRIVE = "onedrive"
SOURCE_UPLOAD = "upload"


def record_receipts(saved_paths, *, source: str, received_at: datetime | None = None,
                    gmail_message_id: str | None = None) -> None:
    """Store one receipt per staged file. Never raises: a missing receipt falls back to upload time."""
    from vim_database.database import db, write_lock
    from vim_database.models import DocumentReceipt

    received_at = received_at or get_ist_now()
    try:
        with write_lock:
            for path in saved_paths:
                name = Path(path).name
                if DocumentReceipt.query.filter_by(StoredFileName=name).first():
                    continue
                db.session.add(DocumentReceipt(
                    StoredFileName=name,
                    ReceivedAt=received_at,
                    Source=source,
                    GmailMessageId=gmail_message_id,
                ))
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.error("[RECEIPT] Could not record receipt(s) for %s: %s", source, e)


def find_receipt(file_path):
    """The receipt for a stored file path or name, or None."""
    from vim_database.models import DocumentReceipt

    if not file_path:
        return None
    return DocumentReceipt.query.filter_by(StoredFileName=Path(str(file_path)).name).first()
