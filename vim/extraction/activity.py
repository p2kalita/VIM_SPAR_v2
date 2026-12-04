"""
What the activity window shows: files being processed in the background, and
how the recent ones ended. Reads the in-memory jobs; stores nothing.
"""

from __future__ import annotations

import time

from flask import url_for

from vim.extraction import jobs, rejections

DONE_SECONDS = 15   # how long a success stays after its job completes

RUNNING, DONE, PROBLEM = "running", "done", "problem"

SOURCE_LABELS = {
    "onedrive": "OneDrive",
    "gmail": "Gmail",
    "outlook": "Outlook",
    "upload": "Upload",
}

# Steps named by process_saved_file().
STEP_LABELS = {
    "classifying image": "Checking the document",
    "parsing text": "Checking the document",
    "classifying document": "Checking the document",
    "extracting image": "Reading the invoice",
    "extracting": "Reading the invoice",
    "checking vendor": "Checking the vendor",
    "done": "Checking the vendor",
}

HELD_LABELS = {
    rejections.REASON_NEW_VENDOR: "Vendor not registered",
    rejections.REASON_INCOMPLETE_HEADER: "Vendor name missing",
    rejections.REASON_NOT_INVOICE: "Not recognised as an invoice",
}


def step_label(step: str | None) -> str:
    return STEP_LABELS.get((step or "").split(" status=")[0], "Checking the document")


def current_items() -> list[dict]:
    now = time.time()
    listed = []
    for job in jobs.started_jobs():
        age = now - job["completed_at"] if job["completed_at"] else 0
        if age <= jobs.JOB_RETENTION_SECONDS:
            listed += [(job, age, i, entry) for i, entry in enumerate(job["files"])]

    held = _held_documents([e["stored_file_name"] for _, _, _, e in listed if e["status"] in HELD_LABELS])
    items = []
    for job, age, index, entry in listed:
        result = _result(job, entry, held)
        if result is None or (result[0] == DONE and age > DONE_SECONDS):
            continue
        kind, text, link = result
        seconds = entry["elapsed_seconds"]
        if kind == RUNNING:
            seconds = now - entry["started_at"] if entry["started_at"] else None
        items.append({
            "id": f"{job['id']}-{index}",
            "name": entry["file_name"],
            "source": SOURCE_LABELS.get(entry["source"], ""),
            "seconds": None if seconds is None else int(seconds),
            "kind": kind,
            "text": text,
            "link": link,
        })
    return items


def _held_documents(stored_names: list[str]) -> dict:
    if not stored_names:
        return {}
    from vim_database.models import RejectedDocument

    rows = RejectedDocument.query.filter(RejectedDocument.StoredFileName.in_(stored_names))
    return {row.StoredFileName: row for row in rows}


def _result(job: dict, entry: dict, held: dict) -> tuple[str, str, dict | None] | None:
    """(kind, text, link), or None when there is nothing left to show."""
    status = entry["status"]
    if status == "queued":
        return RUNNING, "Waiting", None
    if status == "processing":
        return RUNNING, step_label(entry["step"]), None

    if entry["invoice_id"] is not None:
        if job["status"] != "complete":
            return RUNNING, "Validating" if job["validating"] else "Waiting to validate", None
        link = {
            "url": url_for("admin_invoice_view", invoice_id=entry["invoice_id"]),
            "text": "Open invoice",
            "new_tab": True,   # it shows the bare document, with no way back
        }
        if job.get("validation_error"):
            return PROBLEM, f"Saved, but not validated: {job['validation_error']}"[:300], link
        return DONE, "Saved", link

    if status in (rejections.REASON_EMPTY, rejections.REASON_IRRELEVANT):
        return DONE, "Not an invoice, rejected automatically", None

    if status in HELD_LABELS:
        row = held.get(entry["stored_file_name"])
        if row is None:
            return PROBLEM, HELD_LABELS[status], None
        if row.Decision != rejections.DECISION_PENDING:
            return None
        link = {"url": url_for("admin_rejected_document_detail", rejection_id=row.RejectionID), "text": "Resolve"}
        return PROBLEM, HELD_LABELS.get(row.Reason, HELD_LABELS[status]), link

    return PROBLEM, f"Failed: {entry['detail'] or status}", None
