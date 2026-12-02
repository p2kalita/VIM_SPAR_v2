"""Tasks 3.2-3.5: configuration, sign-in, account lifecycle, token errors."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import outlook_fakes as fk


# --------------------------------------------------------------------------
# 3.2 configuration
# --------------------------------------------------------------------------
def test_missing_settings_listed(monkeypatch):
    from vim.outlook import service

    monkeypatch.setattr(service, "_reload_env", lambda: None)
    for name in service.REQUIRED_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "abc")
    assert service.missing_settings() == ["OUTLOOK_CLIENT_SECRET", "OUTLOOK_TENANT_ID"]
    assert service.oauth_configured() is False


def test_configured(outlook_env):
    from vim.outlook import service

    assert service.missing_settings() == []
    assert service.oauth_configured() is True


@pytest.mark.parametrize("raw, expected", [
    ("5", 30), ("30", 30), ("90", 90), ("99999", 3600), ("abc", 60), (None, 60),
])
def test_poll_seconds_clamped(raw, expected):
    from vim.outlook import service

    assert service.clamp_poll_seconds(raw) == expected


def test_default_poll_seconds_from_env(monkeypatch):
    from vim.outlook import service

    monkeypatch.setenv("OUTLOOK_POLL_SECONDS", "10")
    assert service.default_poll_seconds() == 30
    monkeypatch.delenv("OUTLOOK_POLL_SECONDS")
    assert service.default_poll_seconds() == 60


# --------------------------------------------------------------------------
# 3.3 sign-in and watermark rules
# --------------------------------------------------------------------------
def _graph(monkeypatch):
    from vim.outlook import service

    graph = fk.FakeGraph()
    monkeypatch.setattr(service, "_http_get", graph.get)
    return graph


def test_auth_flow_round_trip(ctx, outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch)
    _graph(monkeypatch)
    flow = service.build_auth_flow("http://localhost:5000/admin/outlook/callback")
    assert flow["auth_uri"].startswith("https://login.microsoftonline.com/")
    assert flow["kwargs"]["scopes"] == ["Mail.Read", "User.Read"]

    result = service.complete_auth_flow(flow, {"code": "c", "state": "st-1"})
    assert result["email"] == "ap@company.test"
    assert "ap@company.test" in result["token_json"]


def test_build_auth_flow_requires_config(ctx, monkeypatch):
    from vim.outlook import service

    monkeypatch.setattr(service, "_reload_env", lambda: None)
    for name in service.REQUIRED_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(service.OutlookConnectError, match="OUTLOOK_CLIENT_ID"):
        service.build_auth_flow("http://localhost/cb")


def test_callback_denied(ctx, outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch)
    with pytest.raises(service.OutlookConnectError, match="cancelled or access was denied"):
        service.complete_auth_flow({"state": "st-1"}, {
            "error": "access_denied", "error_description": "AADSTS65004: User declined", "state": "st-1",
        })


def test_callback_consent_required(ctx, outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch, code_result={
        "error": "invalid_grant",
        "error_description": "AADSTS65001: The user or administrator has not consented",
    })
    with pytest.raises(service.OutlookConnectError, match="Admin consent is required"):
        service.complete_auth_flow({"state": "st-1"}, {"code": "c", "state": "st-1"})


def test_callback_state_mismatch(ctx, outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch)
    with pytest.raises(service.OutlookConnectError, match="state mismatch"):
        service.complete_auth_flow({"state": "st-1"}, {"code": "c", "state": "other"})


def test_first_connect_ignores_mail_before_now(ctx):
    from vim.outlook import service

    before = datetime.now(timezone.utc).replace(microsecond=0)
    row, resumed = service.save_connection(fk.token_json(), "ap@company.test", user_id=7)
    assert resumed is False
    assert service._parse_iso(row.AfterReceivedAt) >= before
    assert row.Enabled is True and row.NeedsReconnect is False
    assert row.ConnectedByUserID == 7


def test_same_mailbox_reconnect_keeps_watermark(ctx):
    from vim.outlook import service

    old = datetime.now(timezone.utc) - timedelta(days=1)
    row = fk.connect_account(watermark=old, needs_reconnect=True, folder_id="vendor-id")
    row.LastError = "Microsoft sign-in expired"
    row, resumed = service.save_connection(fk.token_json(), "AP@Company.test")
    assert resumed is True
    assert row.AfterReceivedAt == fk.iso(old)
    assert row.NeedsReconnect is False and row.LastError is None
    assert row.FolderId == "vendor-id"


def test_different_mailbox_starts_fresh(ctx):
    from vim.outlook import service

    old = datetime.now(timezone.utc) - timedelta(days=1)
    fk.connect_account(watermark=old, folder_id="vendor-id")
    row, resumed = service.save_connection(fk.token_json("other@company.test"), "other@company.test")
    assert resumed is False
    assert service._parse_iso(row.AfterReceivedAt) > old
    assert row.FolderId is None


def test_connect_after_disconnect_starts_fresh(ctx):
    from vim.outlook import service

    old = datetime.now(timezone.utc) - timedelta(days=1)
    fk.connect_account(watermark=old)
    service.disconnect_account()
    row, resumed = service.save_connection(fk.token_json(), "ap@company.test")
    assert resumed is False
    assert service._parse_iso(row.AfterReceivedAt) > old


# --------------------------------------------------------------------------
# 3.4 lifecycle and settings
# --------------------------------------------------------------------------
def test_disconnect_keeps_history(ctx):
    from vim.outlook import service
    from vim_database.database import db
    from vim_database.models import OutlookIngestedMessage

    fk.connect_account()
    db.session.add(OutlookIngestedMessage(InternetMessageId="<x@y>", Status="ingested"))
    db.session.commit()
    service.disconnect_account()
    row = service.get_account()
    assert row.TokenJson is None and row.Enabled is False
    assert service.connection_state(row) == service.STATE_NOT_CONNECTED
    assert [m.InternetMessageId for m in service.recent_messages()] == ["<x@y>"]


def test_pause_resume_and_states(ctx):
    from vim.outlook import service

    fk.connect_account()
    assert service.connection_state() == service.STATE_CONNECTED
    service.set_enabled(False)
    assert service.connection_state() == service.STATE_PAUSED
    service.set_enabled(True)
    assert service.connection_state() == service.STATE_CONNECTED


def test_ignore_mail_before_now(ctx):
    from vim.outlook import service

    old = datetime.now(timezone.utc) - timedelta(days=2)
    fk.connect_account(watermark=old)
    service.ignore_mail_before_now()
    assert service._parse_iso(service.get_account().AfterReceivedAt) > old


def test_save_settings(ctx):
    from vim.outlook import service

    fk.connect_account()
    service.save_settings(folder_id="vendor-id", folder_name="Inbox / Vendor Invoices",
                          sender_filter="Billing@Vendor-A.com, ap@B.com\nbilling@vendor-a.com",
                          poll_seconds=5)
    row = service.get_account()
    assert row.FolderId == "vendor-id" and row.FolderName == "Inbox / Vendor Invoices"
    assert row.SenderFilter == "billing@vendor-a.com\nap@b.com"
    assert service.sender_set(row) == {"billing@vendor-a.com", "ap@b.com"}
    assert row.PollSeconds == 30

    service.save_settings(folder_id="", sender_filter="")
    row = service.get_account()
    assert row.FolderId is None and row.FolderName is None
    assert row.SenderFilter is None


def test_sender_filter_too_long(ctx):
    from vim.outlook import service

    fk.connect_account()
    with pytest.raises(ValueError, match="too long"):
        service.save_settings(sender_filter=" ".join(f"user{i}@example.com" for i in range(100)))


def test_recent_messages_newest_first(ctx):
    from vim.outlook import service
    from vim_database.database import db
    from vim_database.models import OutlookIngestedMessage

    base = datetime(2026, 12, 1, 10, 0)
    for i in range(3):
        db.session.add(OutlookIngestedMessage(InternetMessageId=f"<{i}>", Status="ingested",
                                              CreatedDate=base + timedelta(minutes=i)))
    db.session.commit()
    assert [m.InternetMessageId for m in service.recent_messages()] == ["<2>", "<1>", "<0>"]


# --------------------------------------------------------------------------
# 3.5 token acquisition and error classification
# --------------------------------------------------------------------------
def test_token_refresh_saves_cache(ctx, outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch, refreshed=True)
    row = fk.connect_account()
    assert service._access_token(row) == "tok"
    assert "refreshed" in service.get_account().TokenJson


@pytest.mark.parametrize("result, reason", [
    (None, "sign-in expired"),
    ({"error": "invalid_grant", "error_description": "AADSTS700082: expired"}, "sign-in expired"),
    ({"error": "interaction_required", "error_description": "AADSTS50076: MFA"}, "sign-in expired"),
    ({"error": "invalid_client", "error_description": "AADSTS7000222: secret expired"}, "client secret"),
    ({"error": "invalid_client", "error_description": "AADSTS7000215: invalid secret"}, "client secret"),
])
def test_token_errors_need_reconnect(ctx, outlook_env, monkeypatch, result, reason):
    from vim.outlook import service

    fk.install_msal(monkeypatch, silent_result=result)
    row = fk.connect_account()
    with pytest.raises(service.OutlookAuthError) as info:
        service._access_token(row)
    assert reason in info.value.reason.lower()


def test_no_cached_account_needs_reconnect(ctx, outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch)
    row = fk.connect_account()
    row.TokenJson = "{}"
    with pytest.raises(service.OutlookAuthError):
        service._access_token(row)


def test_temporary_token_error(ctx, outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch, silent_result={"error": "temporarily_unavailable",
                                                "error_description": "try later"})
    row = fk.connect_account()
    with pytest.raises(service.OutlookGraphError) as info:
        service._access_token(row)
    assert info.value.temporary is True


def _sync(app):
    from vim.outlook import service

    return service.sync_inbox(app)


def test_sync_marks_needs_reconnect_on_expired_secret(app, outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch, silent_result={
        "error": "invalid_client", "error_description": "AADSTS7000222: The provided client secret keys are expired",
    })
    with app.app_context():
        fk.connect_account()
    summary = _sync(app)
    with app.app_context():
        row = service.get_account()
        assert row.NeedsReconnect is True
        assert "client secret" in row.LastError.lower()
        assert service.connection_state(row) == service.STATE_NEEDS_RECONNECT
    assert summary["errors"] == 1


@pytest.mark.parametrize("status, headers, expect", [
    (429, {"Retry-After": "120"}, "throttled"),
    (503, {}, "unavailable"),
])
def test_sync_temporary_graph_errors_stay_connected(app, outlook_env, monkeypatch, status, headers, expect):
    from vim.outlook import service

    fk.install_msal(monkeypatch)
    graph = _graph(monkeypatch)
    graph.fail["/messages"] = fk.FakeResponse(status=status, body={}, headers=headers)
    with app.app_context():
        fk.connect_account()
    _sync(app)
    with app.app_context():
        row = service.get_account()
        assert row.NeedsReconnect is False
        assert expect in row.LastError
        assert service.connection_state(row) == service.STATE_CONNECTED


def test_short_retry_after_is_honoured_once(app, outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch)
    graph = _graph(monkeypatch)
    waits = []
    monkeypatch.setattr(service, "_sleep", waits.append)
    real_get = graph.get
    state = {"n": 0}

    def flaky(url, *, headers, params):
        if "/messages" in url and state["n"] == 0:
            state["n"] += 1
            return fk.FakeResponse(status=429, body={}, headers={"Retry-After": "2"})
        return real_get(url, headers=headers, params=params)

    monkeypatch.setattr(service, "_http_get", flaky)
    with app.app_context():
        fk.connect_account()
    _sync(app)
    assert waits == [2]
    with app.app_context():
        assert service.get_account().LastError is None


def test_sync_403_shows_permission_message(app, outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch)
    graph = _graph(monkeypatch)
    graph.fail["/messages"] = fk.FakeResponse(status=403, body={"error": {"code": "ErrorAccessDenied"}})
    with app.app_context():
        fk.connect_account()
    _sync(app)
    with app.app_context():
        row = service.get_account()
        assert row.NeedsReconnect is False
        assert "Mail.Read" in row.LastError


def test_sync_401_needs_reconnect(app, outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch)
    graph = _graph(monkeypatch)
    graph.fail["/messages"] = fk.FakeResponse(status=401, body={})
    with app.app_context():
        fk.connect_account()
    _sync(app)
    with app.app_context():
        assert service.get_account().NeedsReconnect is True


def test_network_error_is_temporary(app, outlook_env, monkeypatch):
    import requests
    from vim.outlook import service

    fk.install_msal(monkeypatch)

    def boom(url, *, headers, params):
        raise requests.ConnectionError("connection refused")

    monkeypatch.setattr(service, "_http_get", boom)
    with app.app_context():
        fk.connect_account()
    _sync(app)
    with app.app_context():
        row = service.get_account()
        assert row.NeedsReconnect is False
        assert "Could not reach Microsoft Graph" in row.LastError
