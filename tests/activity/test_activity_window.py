"""Task 3.1: where the activity window appears."""

from __future__ import annotations

from pathlib import Path

MARK = b'id="activity"'


def test_on_admin_pages(admin_client):
    for path in ("/admin/rejected_documents", "/admin/invoice_upload"):
        assert MARK in admin_client.get(path).data


def test_not_on_upload_progress_page(app, admin_client):
    from vim.extraction import jobs

    job_id = jobs.create_job([("uploads/a.pdf", "a.pdf")])
    resp = admin_client.get(f"/admin/invoice_upload/progress/{job_id}")
    assert resp.status_code == 200 and MARK not in resp.data


def test_not_for_users_without_permission(user_client):
    # Vendors can upload, so they see an admin-layout page.
    resp = user_client.get("/admin/invoice_upload")
    assert resp.status_code == 200 and MARK not in resp.data


def test_script_never_inserts_html():
    text = (Path(__file__).resolve().parents[2] / "templates/_activity_window.html").read_text(encoding="utf-8")
    assert "textContent" in text
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert unsafe not in text
