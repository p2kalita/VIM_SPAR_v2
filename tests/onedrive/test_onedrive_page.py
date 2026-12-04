"""Tasks 3.1-3.3: outcomes, admin page and documented settings."""

from __future__ import annotations

import pytest

from vim.onedrive import service


def _add(name, **kwargs):
    from vim_database.database import db
    from vim_database.models import OneDriveIngestedFile

    row = OneDriveIngestedFile(FileName=name, StoredFileName=f"s_{name}",
                               StoragePath=f"uploads/s_{name}", **kwargs)
    db.session.add(row)
    db.session.commit()
    return row


# --------------------------------------------------------------------------
# 3.1 Outcomes
# --------------------------------------------------------------------------
def test_processed_links_invoice(ctx):
    from vim_database.database import db
    from vim_database.models import InvoiceDocument

    _add("a.pdf")
    db.session.add(InvoiceDocument(InvoiceID=812, FileName="a.pdf", FileType="PDF",
                                   StoragePath="uploads/s_a.pdf"))
    db.session.commit()
    item = service.recent_files()[0]
    assert (item["label"], item["invoice_id"]) == ("Processed", 812)


@pytest.mark.parametrize("decision, label", [
    ("DECISION_PENDING", "Pending"),
    ("DECISION_STOPPED", "Dismissed"),
    ("DECISION_AUTO_REJECTED", "Not invoice"),
])
def test_held_document_outcomes(ctx, decision, label):
    from vim.extraction import rejections
    from vim_database.database import db
    from vim_database.models import RejectedDocument

    _add("a.pdf")
    held = RejectedDocument(Reason="vendor", Decision=getattr(rejections, decision),
                            FileName="a.pdf", StoredFileName="s_a.pdf")
    db.session.add(held)
    db.session.commit()
    item = service.recent_files()[0]
    assert (item["label"], item["rejection_id"]) == (label, held.RejectionID)


def test_in_progress_then_no_invoice(ctx, monkeypatch):
    from vim.extraction import jobs

    job_id = jobs.create_job([("uploads/s_a.pdf", "a.pdf")])
    _add("a.pdf", JobID=job_id)
    assert service.recent_files()[0]["label"] == "In progress"
    monkeypatch.setattr(jobs, "get_job", lambda job_id: None)   # VIM restarted
    item = service.recent_files()[0]
    assert item["label"] == "No invoice" and "by hand" in item["detail"]


# --------------------------------------------------------------------------
# 3.2 Page
# --------------------------------------------------------------------------
@pytest.mark.parametrize("method", ["get", "post"])
def test_non_admin_refused(user_client, folder, started, method):
    (folder / "a.pdf").write_bytes(b"%PDF")
    resp = getattr(user_client, method)("/admin/onedrive")
    assert resp.status_code in (302, 403)
    assert "/admin/onedrive" not in resp.headers.get("Location", "")
    assert started == []


def test_unconfigured_message(admin_client, folder, monkeypatch):
    monkeypatch.setenv("ONEDRIVE_FOLDER", "")
    body = admin_client.get("/admin/onedrive").get_data(as_text=True)
    assert "OneDrive ingest is off" in body and "Check now" not in body


def test_missing_folder_message(admin_client, folder, monkeypatch):
    monkeypatch.setenv("ONEDRIVE_FOLDER", str(folder / "nope"))
    assert "This folder cannot be read" in admin_client.get("/admin/onedrive").get_data(as_text=True)


def test_check_now_imports_and_lists_newest_first(admin_client, folder, started):
    (folder / "first.pdf").write_bytes(b"%PDF 1")
    (folder / "second.pdf").write_bytes(b"%PDF 2")
    (folder / "partial.pdf").write_bytes(b"")
    body = admin_client.post("/admin/onedrive", follow_redirects=True).get_data(as_text=True)
    assert len(started) == 1
    assert "2 sent to extraction, 0 skipped, 1 waiting" in body
    assert "partial.pdf" in body and "Empty so far." in body
    assert body.index("second.pdf") < body.index("first.pdf")
    assert "In progress" in body


# --------------------------------------------------------------------------
# 3.3 Settings
# --------------------------------------------------------------------------
def test_windows_path_loads_from_env_file(tmp_path):
    from dotenv import dotenv_values

    path = r"C:\Users\new\OneDrive - Company\VIM-Invoices"
    env = tmp_path / ".env"
    env.write_text(f"ONEDRIVE_FOLDER='{path}'\n", encoding="utf-8")
    assert dotenv_values(env)["ONEDRIVE_FOLDER"] == path
