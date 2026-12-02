"""Tasks 5.1-5.2: Outlook admin routes and page."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

import outlook_fakes as fk


@pytest.fixture
def graph(outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch)
    g = fk.FakeGraph()
    monkeypatch.setattr(service, "_http_get", g.get)
    return g


def _account(app, **kwargs):
    with app.app_context():
        return fk.connect_account(**kwargs).AccountID


# --------------------------------------------------------------------------
# Access
# --------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/admin/outlook", "/admin/outlook/connect", "/admin/outlook/callback"])
def test_non_admin_refused(user_client, path):
    resp = user_client.get(path)
    assert resp.status_code in (302, 403)
    if resp.status_code == 302:
        assert "/admin/outlook" not in resp.headers["Location"]


# --------------------------------------------------------------------------
# Connect / callback
# --------------------------------------------------------------------------
def test_connect_blocked_when_unconfigured(admin_client, monkeypatch):
    from vim.outlook import service

    monkeypatch.setattr(service, "_reload_env", lambda: None)
    for name in service.REQUIRED_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    resp = admin_client.get("/admin/outlook/connect", follow_redirects=True)
    body = resp.get_data(as_text=True)
    assert "OUTLOOK_CLIENT_ID" in body and "OUTLOOK_TENANT_ID" in body
    assert "Connect Outlook</a>" not in body


def test_connect_redirects_to_microsoft_and_callback_connects(app, admin_client, graph):
    from vim.outlook import service

    resp = admin_client.get("/admin/outlook/connect")
    assert resp.status_code == 302
    assert resp.headers["Location"].startswith("https://login.microsoftonline.com/")
    with admin_client.session_transaction() as sess:
        assert "auth_uri" not in sess["outlook_auth_flow"]

    resp = admin_client.get("/admin/outlook/callback?code=abc&state=st-1", follow_redirects=True)
    assert "Connected ap@company.test" in resp.get_data(as_text=True)
    with app.app_context():
        row = service.get_account()
        assert row.Email == "ap@company.test"
        assert service.connection_state(row) == service.STATE_CONNECTED


def test_callback_without_flow(admin_client, graph):
    resp = admin_client.get("/admin/outlook/callback?code=abc&state=st-1", follow_redirects=True)
    assert "Outlook was not connected" in resp.get_data(as_text=True)


def test_callback_consent_error_shown(admin_client, graph):
    admin_client.get("/admin/outlook/connect")
    resp = admin_client.get(
        "/admin/outlook/callback?error=invalid_request&state=st-1"
        "&error_description=AADSTS90094%3A+admin+approval+required",
        follow_redirects=True,
    )
    assert "Admin consent is required" in resp.get_data(as_text=True)


# --------------------------------------------------------------------------
# POST actions
# --------------------------------------------------------------------------
def _post(client, **form):
    return client.post("/admin/outlook", data=form, follow_redirects=True)


def test_pause_resume_disconnect(app, admin_client, graph):
    from vim.outlook import service

    _account(app)
    _post(admin_client, action="pause")
    with app.app_context():
        assert service.connection_state() == service.STATE_PAUSED
    _post(admin_client, action="resume")
    with app.app_context():
        assert service.connection_state() == service.STATE_CONNECTED
    _post(admin_client, action="disconnect")
    with app.app_context():
        assert service.connection_state() == service.STATE_NOT_CONNECTED


def test_ignore_old(app, admin_client, graph):
    from vim.outlook import service

    old = datetime.now().astimezone() - timedelta(days=3)
    _account(app, watermark=old)
    _post(admin_client, action="ignore_old")
    with app.app_context():
        assert service._parse_iso(service.get_account().AfterReceivedAt) > old


def test_save_settings(app, admin_client, graph):
    from vim.outlook import service

    _account(app)
    resp = _post(admin_client, action="save", folder_id="vendor-id",
                 folder_ids=["inbox-id", "vendor-id"],
                 folder_names=["Inbox", "Inbox / Vendor Invoices"],
                 sender_filter="Billing@Vendor-A.com", poll_seconds="10")
    assert "settings saved" in resp.get_data(as_text=True)
    with app.app_context():
        row = service.get_account()
        assert (row.FolderId, row.FolderName) == ("vendor-id", "Inbox / Vendor Invoices")
        assert row.SenderFilter == "billing@vendor-a.com"
        assert row.PollSeconds == 30


def test_save_settings_too_long_sender_list(app, admin_client, graph):
    _account(app)
    resp = _post(admin_client, action="save",
                 sender_filter="\n".join(f"user{i}@example.com" for i in range(100)))
    assert "too long" in resp.get_data(as_text=True)


def test_sync_now(app, admin_client, graph, monkeypatch, tmp_path):
    from vim.extraction import jobs
    from vim.extraction import service as extraction_service

    monkeypatch.setattr(extraction_service, "stage_bytes",
                        lambda name, data: (tmp_path / f"s_{name}", name))
    monkeypatch.setattr(jobs, "create_job", lambda staged: "job-x")
    monkeypatch.setattr(jobs, "start_job", lambda *a: None)
    _account(app)
    graph.add(received=datetime.now().astimezone())
    resp = _post(admin_client, action="sync")
    assert "1 sent to extraction" in resp.get_data(as_text=True)


def test_sync_now_when_not_connected(admin_client, graph):
    resp = _post(admin_client, action="sync")
    assert "Connect Outlook first" in resp.get_data(as_text=True)


# --------------------------------------------------------------------------
# 5.2 page rendering
# --------------------------------------------------------------------------
def test_page_needs_reconnect_shows_reason(app, admin_client, graph):
    from vim_database.database import db

    with app.app_context():
        row = fk.connect_account(needs_reconnect=True)
        row.LastError = "The client secret is invalid or expired. Renew OUTLOOK_CLIENT_SECRET"
        db.session.commit()
    body = admin_client.get("/admin/outlook").get_data(as_text=True)
    assert "Needs reconnect" in body
    assert "client secret is invalid or expired" in body
    assert "Reconnect Outlook" in body
    assert 'value="sync"' not in body
    assert graph.calls == []           # no folder lookup while broken


def test_page_connected_lists_folders(app, admin_client, graph):
    _account(app)
    body = admin_client.get("/admin/outlook").get_data(as_text=True)
    assert "Connected" in body
    assert "Inbox / Vendor Invoices" in body
    assert "Outlook ingest" in body          # sidebar entry


def test_page_folder_lookup_failure_still_renders(app, admin_client, graph):
    graph.fail["/mailFolders"] = fk.FakeResponse(status=503, body={})
    _account(app)
    resp = admin_client.get("/admin/outlook")
    assert resp.status_code == 200
    assert "unavailable" in resp.get_data(as_text=True)


def test_page_recent_emails_newest_first(app, admin_client, graph):
    from vim_database.database import db
    from vim_database.models import OutlookIngestedMessage

    _account(app)
    base = datetime(2026, 12, 1, 10, 0)
    with app.app_context():
        for i, subject in enumerate(["first", "second", "third"]):
            db.session.add(OutlookIngestedMessage(
                InternetMessageId=f"<{i}>", Subject=f"subject-{subject}", Status="ingested",
                FromAddress="billing@vendor.test", AttachmentNames=f"{subject}.pdf",
                CreatedDate=base + timedelta(minutes=i)))
        db.session.commit()
    body = admin_client.get("/admin/outlook").get_data(as_text=True)
    assert body.index("subject-third") < body.index("subject-second") < body.index("subject-first")
    assert "third.pdf" in body and "billing@vendor.test" in body


def test_page_not_connected(admin_client, graph):
    body = admin_client.get("/admin/outlook").get_data(as_text=True)
    assert "Not connected" in body and "Connect Outlook" in body
