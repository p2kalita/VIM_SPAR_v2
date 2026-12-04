"""
Resolve a held document from its database row, whichever way the file arrived:
continue to an invoice and validation, or stop.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from vim.extraction import rejections
from vim_logger import get_logger

logger = get_logger("vim.extraction.resolve")

ACTION_VENDOR = "vendor"
ACTION_PROCESS = "process"
ACTION_STOP = "stop"

_CONTINUE_ACTIONS = {
    rejections.REASON_NEW_VENDOR: ACTION_VENDOR,
    rejections.REASON_INCOMPLETE_HEADER: ACTION_VENDOR,
    rejections.REASON_NOT_INVOICE: ACTION_PROCESS,
}

_lock = threading.Lock()
_running: set[int] = set()


@dataclass
class Outcome:
    message: str
    level: str = "warning"          # flash category
    invoice_id: int | None = None   # set when an invoice was saved


def continue_action(row) -> str | None:
    """How this document can continue, or None when it is already decided."""
    if row.Decision != rejections.DECISION_PENDING:
        return None
    return _CONTINUE_ACTIONS.get(row.Reason)


def is_open(row) -> bool:
    """True while the document can still be decided."""
    return continue_action(row) is not None and row.RejectionID not in _running


def resolve(rejection_id: int, action: str, vendor_name: str = "", user_id=None) -> Outcome:
    with _lock:
        if rejection_id in _running:
            return Outcome("This document is already being processed.")
        _running.add(rejection_id)
    try:
        return _resolve(rejection_id, action, (vendor_name or "").strip(), user_id)
    finally:
        with _lock:
            _running.discard(rejection_id)


def _resolve(rejection_id: int, action: str, vendor_name: str, user_id) -> Outcome:
    from vim.extraction import service
    from vim.extraction.json_store import find_by_stored_name
    from vim_database.database import db
    from vim_database.models import RejectedDocument

    # Read the decision again: another request may have just finished.
    row = db.session.get(RejectedDocument, rejection_id, populate_existing=True)
    allowed = continue_action(row) if row is not None else None
    if allowed is None:
        return Outcome("This document has already been decided.")
    if action not in (allowed, ACTION_STOP):
        return Outcome("That action does not apply to this document.")
    stored, name = row.StoredFileName, row.FileName

    if action == ACTION_STOP:
        service.discard_pending_upload(stored, name, user_id=user_id)
        return Outcome(f"Stopped '{name}'. No invoice was created.", "info")

    if action == ACTION_VENDOR and not vendor_name:
        return Outcome("Enter the vendor name to continue.", "danger")

    saved_path = service.resolve_pending_upload(stored)
    if saved_path is None or (action == ACTION_VENDOR and find_by_stored_name(stored) is None):
        return Outcome(f"The data for '{name}' is no longer available. Upload it again.", "danger")

    try:
        if action == ACTION_VENDOR:
            record = service.persist_approved_vendor(
                stored, name, user_id=user_id, skip_invoice_check=True, vendor_name=vendor_name)
        else:
            record = service.process_saved_file(saved_path, name, skip_invoice_check=True)
    except Exception as e:
        logger.exception("[RESOLVE] Failed on '%s'", name)
        db.session.rollback()
        return Outcome(f"Could not process '{name}': {e}", "danger")

    invoice_id = record.get("invoice_id")
    if invoice_id is None:
        if record.get("status") in (rejections.REASON_NEW_VENDOR, rejections.REASON_INCOMPLETE_HEADER):
            return Outcome(f"'{name}' was extracted. Confirm its vendor to continue.", "info")
        reason = record.get("_extraction_error") or record.get("_db_error") or record.get("status")
        return Outcome(f"'{name}' was not saved: {reason}", "danger")

    invoice_id = int(invoice_id)
    rejections.mark_decision(stored, rejections.DECISION_PROCEEDED, user_id=user_id)
    try:
        from vim.validation_setup.validation.run_validation import run_validation

        run_validation(invoice_ids=[invoice_id])
    except Exception as e:
        logger.exception("[RESOLVE] Validation failed for invoice %s", invoice_id)
        return Outcome(f"Saved '{name}' as an invoice, but validation failed: {e}", "danger", invoice_id)
    return Outcome(f"Saved '{name}' as an invoice and validated it.", "success", invoice_id)
