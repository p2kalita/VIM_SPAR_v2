"""Tasks 1.1-2.2: recorded progress, the activity list and its route."""

from __future__ import annotations

import importlib
import re
import time
from pathlib import Path

import pytest

from vim.extraction import activity, jobs, service


@pytest.fixture
def validation(monkeypatch):
    """Replace validation with the given function."""
    module = importlib.import_module("vim.validation_setup.validation.run_validation")
    return lambda fn: monkeypatch.setattr(module, "run_validation", fn)


def _items(app):
    with app.test_request_context():
        return activity.current_items()


def _job(*entries, complete=True, age=0, **job_fields):
    """Register a started job whose files have the given fields."""
    job_id = jobs.create_job([(f"uploads/s{i}.pdf", f"{i}.pdf") for i in range(len(entries))])
    job = jobs._jobs[job_id]
    job["started"] = True
    if complete:
        job.update(status="complete", completed_at=time.time() - age)
    job.update(job_fields)
    for entry, fields in zip(job["files"], entries):
        entry.update(fields)
    return job_id


# --------------------------------------------------------------------------
# 1.1 Steps
# --------------------------------------------------------------------------
def test_steps_reported_in_order(ctx, tmp_path, monkeypatch):
    from vim.extraction import config

    monkeypatch.setattr(config, "validate", lambda app=None: None)
    monkeypatch.setattr(service, "extract_from_file", lambda path, raw_text=None: {})
    monkeypatch.setattr(service, "_persist_record", lambda record, name, path: {"status": "success"})
    path = tmp_path / "a.jpeg"
    path.write_bytes(b"image")
    steps = []
    service.process_saved_file(path, "a.jpeg", skip_invoice_check=True, on_step=steps.append)
    assert steps == ["extracting image", "checking vendor", "done status=success"]
    assert service.process_saved_file(path, "a.jpeg", skip_invoice_check=True)["status"] == "success"


def test_every_step_has_a_label():
    source = Path(service.__file__).read_text(encoding="utf-8")
    steps = {s.split(" status=")[0] for s in re.findall(r'_log\(f?"([^"]+)"\)', source)}
    assert steps and steps <= set(activity.STEP_LABELS)


# --------------------------------------------------------------------------
# 1.2 Job state
# --------------------------------------------------------------------------
def test_job_records_source_step_and_invoice(app, monkeypatch, validation):
    from vim.extraction.receipts import record_receipts

    sources = ["onedrive", "gmail", "outlook", "upload"]
    files = [(f"uploads/{s}.pdf", f"{s}.pdf") for s in sources]
    with app.app_context():
        for (path, _), source in zip(files, sources):
            record_receipts([path], source=source)

    def process(path, name, on_step):
        on_step("extracting")
        return {"status": "success", "invoice_id": 5}

    during = []
    monkeypatch.setattr(service, "process_saved_file", process)
    validation(lambda invoice_ids=None: during.append({i["text"] for i in _items(app)}))
    job_id = jobs.create_job(files)
    assert jobs.started_jobs() == []          # created but not running: not shown
    jobs._run_job(app, job_id, files)
    job = jobs.get_job(job_id)
    assert [f["source"] for f in job["files"]] == sources
    assert {(f["step"], f["invoice_id"]) for f in job["files"]} == {("extracting", 5)}
    assert during == [{"Validating"}] and job["validating"] is False
    assert [i["source"] for i in _items(app)] == ["OneDrive", "Gmail", "Outlook", "Upload"]


def test_failed_source_lookup_and_validation_do_not_stop_job(app, monkeypatch, validation):
    from vim.extraction import receipts

    def fail(*args, **kwargs):
        raise RuntimeError("rules missing")

    monkeypatch.setattr(receipts, "find_receipt", fail)
    monkeypatch.setattr(service, "process_saved_file",
                        lambda path, name, on_step: {"status": "success", "invoice_id": 5})
    validation(fail)
    files = [("uploads/a.pdf", "a.pdf")]
    job_id = jobs.create_job(files)
    jobs._run_job(app, job_id, files)
    job = jobs.get_job(job_id)
    assert job["status"] == "complete" and job["validating"] is False
    item = _items(app)[0]
    assert item["kind"] == "problem" and "Saved, but not validated: rules missing" in item["text"]
    assert item["link"]["url"].endswith("/admin/invoice/5/view")


# --------------------------------------------------------------------------
# 2.1 Activity list
# --------------------------------------------------------------------------
@pytest.mark.parametrize("fields, kind, text", [
    ({"status": "queued"}, "running", "Waiting"),
    ({"status": "processing"}, "running", "Checking the document"),
    ({"status": "processing", "step": "extracting image"}, "running", "Reading the invoice"),
    ({"status": "processing", "step": "done status=success"}, "running", "Checking the vendor"),
    ({"status": "success", "invoice_id": 812}, "running", "Waiting to validate"),
    ({"status": "vendor_not_registered"}, "problem", "Vendor not registered"),
])
def test_while_job_is_running(app, fields, kind, text):
    _job(fields, complete=False)
    item = _items(app)[0]
    assert (item["kind"], item["text"], item["link"]) == (kind, text, None)


@pytest.mark.parametrize("fields, kind, text, link", [
    ({"status": "success", "invoice_id": 812}, "done", "Saved", "/admin/invoice/812/view"),
    ({"status": "needs_review", "invoice_id": 812}, "done", "Saved", "/admin/invoice/812/view"),
    ({"status": "empty"}, "done", "Not an invoice, rejected automatically", None),
    ({"status": "irrelevant"}, "done", "Not an invoice, rejected automatically", None),
    ({"status": "extraction_failed", "detail": "AI down"}, "problem", "Failed: AI down", None),
    ({"status": "error", "detail": "boom"}, "problem", "Failed: boom", None),
    ({"status": "db_error"}, "problem", "Failed: db_error", None),
])
def test_after_job_completes(app, fields, kind, text, link):
    _job(fields)
    item = _items(app)[0]
    assert (item["kind"], item["text"], (item["link"] or {}).get("url")) == (kind, text, link)
    assert (item["link"] or {}).get("new_tab", False) is (link is not None)


@pytest.mark.parametrize("reason, text", [
    ("vendor_not_registered", "Vendor not registered"),
    ("incomplete_header", "Vendor name missing"),
    ("not_invoice", "Not recognised as an invoice"),
])
def test_held_document_until_resolved(app, reason, text):
    from vim_database.database import db
    from vim_database.models import RejectedDocument

    _job({"status": reason})
    with app.app_context():
        row = RejectedDocument(Reason=reason, Decision="pending", FileName="0.pdf", StoredFileName="s0.pdf")
        db.session.add(row)
        db.session.commit()
        rid = row.RejectionID
    item = _items(app)[0]
    assert (item["kind"], item["text"]) == ("problem", text)
    assert item["link"] == {"url": f"/admin/rejected_documents/{rid}", "text": "Resolve"}
    with app.app_context():
        db.session.get(RejectedDocument, rid).Decision = "proceeded"
        db.session.commit()
    assert _items(app) == []


def test_success_clears_and_problem_stays(app):
    entries = ({"status": "success", "invoice_id": 1}, {"status": "error", "detail": "x"})
    _job(*entries, age=10)
    _job(*entries, age=20)
    _job(*entries, age=3601)
    assert [i["kind"] for i in _items(app)] == ["done", "problem", "problem"]


# --------------------------------------------------------------------------
# 2.2 Route
# --------------------------------------------------------------------------
def test_admin_gets_activity(admin_client):
    _job({"status": "queued"}, complete=False)
    resp = admin_client.get("/admin/activity")
    assert [i["name"] for i in resp.get_json()["items"]] == ["0.pdf"]
    assert resp.headers["Cache-Control"] == "no-store"


def test_others_refused_without_flash(app, user_client):
    _job({"status": "queued"}, complete=False)
    for client in (user_client, app.test_client()):
        resp = client.get("/admin/activity")
        assert resp.status_code == 403 and b"0.pdf" not in resp.data
        with client.session_transaction() as sess:
            assert "_flashes" not in sess
