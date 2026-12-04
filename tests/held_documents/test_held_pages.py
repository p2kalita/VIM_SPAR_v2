"""Tasks 2.1-2.4: held document pages and routes."""

from __future__ import annotations

import pytest

VENDOR, MISSING, NOT_INVOICE = "vendor_not_registered", "incomplete_header", "not_invoice"


def _url(rid, tail=""):
    return f"/admin/rejected_documents/{rid}{tail}"


def _resolve(client, rid, **form):
    return client.post(_url(rid, "/resolve"), data=form)


def _decision(app, rid):
    from vim_database.database import db
    from vim_database.models import RejectedDocument

    with app.app_context():
        return db.session.get(RejectedDocument, rid).Decision


def _body(client, url):
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


# --------------------------------------------------------------------------
# 2.1 Routes
# --------------------------------------------------------------------------
def test_non_admin_refused(app, user_client, held):
    rid = held(VENDOR)
    assert _resolve(user_client, rid, action="stop").status_code in (302, 403)
    resp = user_client.get(_url(rid, "/file"))
    assert resp.status_code in (302, 403) and b"file content" not in resp.data
    assert _decision(app, rid) == "pending"


def test_saved_invoice_opens_validation(admin_client, held, validated):
    resp = _resolve(admin_client, held(VENDOR), action="vendor", vendor_name="K-PowerNet LLC")
    assert resp.headers["Location"].endswith("/admin/invoice_validation")
    with admin_client.session_transaction() as sess:
        assert sess["current_invoice_ids"] == validated


def test_failure_returns_to_document(admin_client, held, validated):
    rid = held(VENDOR)
    resp = _resolve(admin_client, rid, action="vendor", vendor_name="")
    assert resp.headers["Location"].endswith(_url(rid))
    assert "Enter the vendor name" in _body(admin_client, _url(rid))


def test_unknown_document(admin_client, held):
    assert _resolve(admin_client, 999, action="stop").status_code == 302
    assert admin_client.get(_url(999, "/file")).status_code == 404


@pytest.mark.parametrize("name, mime, inline", [
    ("a.pdf", "application/pdf", True),
    ("a.jpeg", "image/jpeg", True),
    ("a.html", "text/html", False),
])
def test_file_display(admin_client, held, name, mime, inline):
    resp = admin_client.get(_url(held(VENDOR, name=name), "/file"))
    assert resp.data == b"file content" and resp.mimetype == mime
    assert resp.headers["Content-Disposition"].startswith("inline" if inline else "attachment")


# --------------------------------------------------------------------------
# 2.2 Document page
# --------------------------------------------------------------------------
@pytest.mark.parametrize("reason, shown, hidden", [
    (VENDOR, 'value="vendor"', 'value="process"'),
    (MISSING, 'value="vendor"', 'value="process"'),
    (NOT_INVOICE, 'value="process"', 'value="vendor"'),
])
def test_actions_match_reason(admin_client, held, reason, shown, hidden):
    body = _body(admin_client, _url(held(reason)))
    assert shown in body and 'value="stop"' in body and hidden not in body
    assert "Open original file" in body


def test_no_actions_once_decided(admin_client, held):
    rid = held(VENDOR)
    _resolve(admin_client, rid, action="stop")
    assert 'value="stop"' not in _body(admin_client, _url(rid))


def test_duplicate_warning_links_invoice(admin_client, held, validated):
    first = held(VENDOR, name="1.jpeg", number="00937032-1")
    second = held(VENDOR, name="2.jpeg", number="00937032-1")
    other = held(VENDOR, name="3.jpeg", number="OTHER")
    assert "already exists" not in _body(admin_client, _url(second))
    _resolve(admin_client, first, action="vendor", vendor_name="FirstDigital")
    body = _body(admin_client, _url(second))
    assert "already exists" in body and f"/admin/invoice/{validated[0]}/view" in body
    assert "already exists" not in _body(admin_client, _url(other))


# --------------------------------------------------------------------------
# 2.3 Links
# --------------------------------------------------------------------------
def _link_text(body, rid):
    return body.split(f'href="{_url(rid)}"', 1)[1].split(">", 1)[1].split("</a>", 1)[0].strip()


def test_resolve_links(app, admin_client, held, monkeypatch):
    from vim_database.database import db
    from vim_database.models import OneDriveIngestedFile

    monkeypatch.setattr("vim.onedrive.service._reload_env", lambda: None)
    monkeypatch.setenv("ONEDRIVE_FOLDER", "")
    rid = held(VENDOR)
    with app.app_context():
        db.session.add(OneDriveIngestedFile(FileName="1.jpeg", StoredFileName="stored_1.jpeg"))
        db.session.commit()
    pages = ("/admin/rejected_documents", "/admin/onedrive")
    assert [_link_text(_body(admin_client, p), rid) for p in pages] == ["Resolve", "Resolve"]
    _resolve(admin_client, rid, action="stop")
    assert [_link_text(_body(admin_client, p), rid) for p in pages] == ["View", "Open document"]


# --------------------------------------------------------------------------
# 2.4 Upload page
# --------------------------------------------------------------------------
def test_upload_page_cannot_stop_resolved_document(app, admin_client, held, validated):
    from vim.extraction.json_store import find_by_stored_name
    from vim_database.models import Invoice

    rid = held(VENDOR)
    with admin_client.session_transaction() as sess:
        sess["pending_new_vendor"] = [{"stored_file_name": "stored_1.jpeg", "file_name": "1.jpeg"}]
    _resolve(admin_client, rid, action="vendor", vendor_name="K-PowerNet LLC")
    admin_client.post("/admin/invoice_upload/vendor_decide",
                      data={"action": "stop", "stored_file_name": "stored_1.jpeg"})
    assert _decision(app, rid) == "proceeded"
    assert find_by_stored_name("stored_1.jpeg") is not None
    with app.app_context():
        assert Invoice.query.count() == 1
    with admin_client.session_transaction() as sess:
        assert sess["pending_new_vendor"] == []


def test_upload_page_still_decides_open_documents(app, admin_client, held):
    rid = held(VENDOR)
    with admin_client.session_transaction() as sess:
        sess["pending_new_vendor"] = [{"stored_file_name": "stored_1.jpeg", "file_name": "1.jpeg"}]
    admin_client.post("/admin/invoice_upload/vendor_decide",
                      data={"action": "stop", "stored_file_name": "stored_1.jpeg"})
    assert _decision(app, rid) == "stopped"
