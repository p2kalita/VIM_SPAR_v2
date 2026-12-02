"""Tasks 4.1-4.3: sync_inbox against a fake Graph mailbox."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import outlook_fakes as fk

T0 = datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)   # 09:30 IST


@pytest.fixture
def mailbox(app, outlook_env, monkeypatch, tmp_path):
    """Fake MSAL + Graph + staging + jobs. Yields a namespace of handles."""
    from vim.extraction import jobs
    from vim.extraction import service as extraction_service
    from vim.outlook import service

    fk.install_msal(monkeypatch)
    graph = fk.FakeGraph()
    monkeypatch.setattr(service, "_http_get", graph.get)

    staging = tmp_path / "staged"
    staging.mkdir()
    counter = iter(range(1, 10**6))

    def stage_bytes(filename, data):
        dest = staging / f"{next(counter):04d}_{filename}"
        dest.write_bytes(data)
        return dest, filename

    created = []

    def create_job(staged):
        created.append([name for _, name in staged])
        return f"job-{len(created)}"

    monkeypatch.setattr(extraction_service, "stage_bytes", stage_bytes)
    monkeypatch.setattr(jobs, "create_job", create_job)
    monkeypatch.setattr(jobs, "start_job", lambda app_, job_id, staged: None)

    class NS:
        pass

    ns = NS()
    ns.graph, ns.jobs, ns.app = graph, created, app
    with app.app_context():
        fk.connect_account(watermark=T0 - timedelta(minutes=1))

    def sync():
        return service.sync_inbox(app)

    ns.sync = sync
    return ns


def _messages():
    from vim_database.models import OutlookIngestedMessage

    return OutlookIngestedMessage.query.order_by(OutlookIngestedMessage.IngestID).all()


# --------------------------------------------------------------------------
# Supported attachments enter the extraction flow
# --------------------------------------------------------------------------
def test_two_invoices_and_logo(mailbox):
    mailbox.graph.add(received=T0, attachments=[
        fk.pdf("inv-001.pdf"), fk.pdf("inv-002.pdf"), fk.image("logo.png", size=8 * 1024),
    ])
    summary = mailbox.sync()
    assert summary["ingested"] == 1
    assert mailbox.jobs == [["inv-001.pdf", "inv-002.pdf"]]
    with mailbox.app.app_context():
        (rec,) = _messages()
        assert rec.Status == "ingested"
        assert rec.AttachmentNames == "inv-001.pdf, inv-002.pdf"
        assert rec.JobID == "job-1"


def test_receipts_recorded_with_outlook_source(mailbox):
    from vim_database.models import DocumentReceipt

    mailbox.graph.add(received=datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc),
                      attachments=[fk.pdf("a.pdf"), fk.pdf("b.pdf")])
    with mailbox.app.app_context():
        from vim.outlook import service
        service.get_account().AfterReceivedAt = "2026-11-30T00:00:00Z"
        from vim_database.database import db
        db.session.commit()
    mailbox.sync()
    with mailbox.app.app_context():
        rows = DocumentReceipt.query.all()
        assert len(rows) == 2
        assert {r.Source for r in rows} == {"outlook"}
        assert {r.ReceivedAt for r in rows} == {datetime(2026, 12, 1, 1, 30)}
        assert {r.GmailMessageId for r in rows} == {None}


def test_only_unsupported_files_skipped(mailbox):
    mailbox.graph.add(received=T0, attachments=[{
        **fk.pdf("archive.zip"), "contentType": "application/zip"}])
    mailbox.sync()
    with mailbox.app.app_context():
        (rec,) = _messages()
        assert rec.Status == "skipped"
        assert rec.Detail == "No supported invoice attachments."
    assert mailbox.jobs == []


def test_attached_email_and_cloud_link_skipped(mailbox):
    mailbox.graph.add(received=T0, attachments=[
        fk.other("itemAttachment", "Fwd: invoice"),
        fk.other("referenceAttachment", "invoice.pdf"),
    ])
    mailbox.sync()
    with mailbox.app.app_context():
        (rec,) = _messages()
        assert rec.Status == "skipped"
    assert mailbox.jobs == []


def test_oversized_attachment_skipped_and_named(mailbox):
    mailbox.graph.add(received=T0, attachments=[fk.big_pdf("big.pdf")])
    mailbox.sync()
    with mailbox.app.app_context():
        (rec,) = _messages()
        assert rec.Status == "skipped"
        assert "big.pdf" in rec.Detail and "25 MB" in rec.Detail
    assert not any("$value" in c and "big" in c for c in mailbox.graph.calls)


def test_oversized_next_to_usable_is_noted(mailbox):
    mailbox.graph.add(received=T0, attachments=[fk.pdf("ok.pdf"), fk.big_pdf("big.pdf")])
    mailbox.sync()
    assert mailbox.jobs == [["ok.pdf"]]
    with mailbox.app.app_context():
        (rec,) = _messages()
        assert rec.Status == "ingested" and "big.pdf" in rec.Detail


def test_large_scanned_image_is_kept(mailbox):
    mailbox.graph.add(received=T0, attachments=[fk.image("scan.png", size=60 * 1024)])
    mailbox.sync()
    assert mailbox.jobs == [["scan.png"]]


# --------------------------------------------------------------------------
# Folder and sender filter
# --------------------------------------------------------------------------
def test_custom_folder_ignores_inbox(mailbox):
    from vim.outlook import service

    with mailbox.app.app_context():
        service.save_settings(folder_id="vendor-id", folder_name="Inbox / Vendor Invoices")
    mailbox.graph.add(received=T0, folder="inbox")
    mailbox.graph.add(received=T0 + timedelta(minutes=1), folder="vendor-id",
                      attachments=[fk.pdf("from-folder.pdf")])
    mailbox.sync()
    assert mailbox.jobs == [["from-folder.pdf"]]
    assert any("/mailFolders/vendor-id/messages" in c for c in mailbox.graph.calls)


def test_sender_filter_case_insensitive(mailbox):
    from vim.outlook import service

    with mailbox.app.app_context():
        service.save_settings(sender_filter="billing@vendor-a.com")
    mailbox.graph.add(received=T0, sender="Billing@Vendor-A.com", attachments=[fk.pdf("a.pdf")])
    mailbox.graph.add(received=T0 + timedelta(minutes=1), sender="news@other.com",
                      attachments=[fk.pdf("n.pdf")])
    summary = mailbox.sync()
    assert mailbox.jobs == [["a.pdf"]]
    assert (summary["ingested"], summary["skipped"]) == (1, 1)
    with mailbox.app.app_context():
        statuses = {m.FromAddress: (m.Status, m.Detail) for m in _messages()}
        assert statuses["news@other.com"] == ("skipped", "Sender is not in the sender filter.")


# --------------------------------------------------------------------------
# Each email is ingested once
# --------------------------------------------------------------------------
def test_second_sync_does_not_reingest(mailbox):
    mailbox.graph.add(received=T0)
    mailbox.sync()
    mailbox.sync()
    assert len(mailbox.jobs) == 1


def test_moved_email_not_reingested(mailbox):
    from vim.outlook import service
    from vim_database.database import db

    msg = mailbox.graph.add(received=T0, internet_id="<stable@vendor.test>")
    mailbox.sync()
    # Moving gives the mail a new Graph id; the internet message id stays.
    msg["id"] = "moved-id"
    with mailbox.app.app_context():
        service.get_account().AfterReceivedAt = fk.iso(T0 - timedelta(hours=1))
        db.session.commit()
    mailbox.sync()
    assert len(mailbox.jobs) == 1


def test_missing_internet_message_id_uses_graph_id(mailbox):
    mailbox.graph.add(received=T0, internet_id="")
    mailbox.sync()
    with mailbox.app.app_context():
        (rec,) = _messages()
        assert rec.InternetMessageId.startswith("graph:")


def test_mail_before_watermark_ignored(mailbox):
    mailbox.graph.add(received=T0 - timedelta(days=3))
    mailbox.sync()
    assert mailbox.jobs == []


# --------------------------------------------------------------------------
# Per-email failures do not stop the sync
# --------------------------------------------------------------------------
def test_one_download_failure_others_ingested(mailbox):
    mailbox.graph.add(received=T0, attachments=[fk.pdf("one.pdf")])
    bad = mailbox.graph.add(received=T0 + timedelta(minutes=1), attachments=[fk.pdf("two.pdf")])
    mailbox.graph.add(received=T0 + timedelta(minutes=2), attachments=[fk.pdf("three.pdf")])
    mailbox.graph.fail[f"/me/messages/{bad['id']}/attachments"] = fk.FakeResponse(
        status=404, body={"error": {"code": "ErrorItemNotFound", "message": "gone"}})
    summary = mailbox.sync()
    assert mailbox.jobs == [["one.pdf"], ["three.pdf"]]
    assert summary["errors"] == 1
    with mailbox.app.app_context():
        statuses = [m.Status for m in _messages()]
        assert statuses == ["ingested", "error", "ingested"]
        assert "404" in _messages()[1].Detail
    # Not retried on the next check.
    mailbox.graph.fail.clear()
    mailbox.sync()
    assert len(mailbox.jobs) == 2


def test_staging_failure_recorded(mailbox, monkeypatch):
    from vim.extraction import service as extraction_service

    def broken(filename, data):
        raise OSError("disk full")

    monkeypatch.setattr(extraction_service, "stage_bytes", broken)
    mailbox.graph.add(received=T0)
    mailbox.sync()
    with mailbox.app.app_context():
        (rec,) = _messages()
        assert rec.Status == "error" and "disk full" in rec.Detail


def test_throttle_mid_sync_leaves_email_for_next_check(mailbox):
    from vim.outlook import service

    mailbox.graph.add(received=T0, attachments=[fk.pdf("one.pdf")])
    second = mailbox.graph.add(received=T0 + timedelta(minutes=1), attachments=[fk.pdf("two.pdf")])
    mailbox.graph.fail[f"/me/messages/{second['id']}/attachments"] = fk.FakeResponse(
        status=429, body={}, headers={"Retry-After": "600"})
    mailbox.sync()
    with mailbox.app.app_context():
        assert [m.Status for m in _messages()] == ["ingested"]
        assert "throttled" in service.get_account().LastError
    mailbox.graph.fail.clear()
    mailbox.sync()
    assert mailbox.jobs == [["one.pdf"], ["two.pdf"]]


# --------------------------------------------------------------------------
# 4.2 No new email is missed
# --------------------------------------------------------------------------
def test_burst_of_120_drained_oldest_first(mailbox):
    for i in range(120):
        mailbox.graph.add(received=T0 + timedelta(seconds=i), attachments=[fk.pdf(f"inv-{i:03d}.pdf")])
    totals = []
    for _ in range(5):
        summary = mailbox.sync()
        assert summary["checked"] <= 50
        totals.append(summary["ingested"])
    # The boundary email is re-listed (filter is "ge") and skipped as a duplicate.
    assert totals[0] == 50 and sum(totals) == 120 and totals[-1] == 0
    assert [names[0] for names in mailbox.jobs] == [f"inv-{i:03d}.pdf" for i in range(120)]


def test_restart_after_partial_sync(mailbox, monkeypatch):
    """A crash after some emails: the next sync ingests only the remainder."""
    from vim.extraction import jobs

    for i in range(5):
        mailbox.graph.add(received=T0 + timedelta(minutes=i), attachments=[fk.pdf(f"r{i}.pdf")])

    real_create = jobs.create_job
    state = {"n": 0}

    def crash_on_third(staged):
        state["n"] += 1
        if state["n"] == 3:
            raise RuntimeError("process killed")
        return real_create(staged)

    monkeypatch.setattr(jobs, "create_job", crash_on_third)
    mailbox.sync()
    monkeypatch.setattr(jobs, "create_job", real_create)
    mailbox.sync()
    assert [names[0] for names in mailbox.jobs] == ["r0.pdf", "r1.pdf", "r2.pdf", "r3.pdf", "r4.pdf"]


def test_same_timestamp_messages_each_once(mailbox):
    mailbox.graph.add(received=T0, attachments=[fk.pdf("x.pdf")])
    mailbox.graph.add(received=T0, attachments=[fk.pdf("y.pdf")])
    mailbox.sync()
    mailbox.sync()
    assert sorted(n[0] for n in mailbox.jobs) == ["x.pdf", "y.pdf"]


def test_full_page_of_duplicates_moves_on(mailbox, monkeypatch):
    """More than one page sharing one timestamp must not pin the watermark."""
    from vim.outlook import service

    monkeypatch.setattr(service, "PAGE_SIZE", 3)
    for i in range(5):
        mailbox.graph.add(received=T0, attachments=[fk.pdf(f"s{i}.pdf")])
    for _ in range(3):
        mailbox.sync()
    assert sorted(n[0] for n in mailbox.jobs) == [f"s{i}.pdf" for i in range(5)]


def test_watermark_advances(mailbox):
    from vim.outlook import service

    mailbox.graph.add(received=T0 + timedelta(minutes=5))
    mailbox.sync()
    with mailbox.app.app_context():
        assert service.get_account().AfterReceivedAt == fk.iso(T0 + timedelta(minutes=5))


def test_bad_watermark_resets_to_now(mailbox):
    from vim.outlook import service
    from vim_database.database import db

    with mailbox.app.app_context():
        service.get_account().AfterReceivedAt = "garbage"
        db.session.commit()
    mailbox.graph.add(received=T0)
    mailbox.sync()
    assert mailbox.jobs == []
    with mailbox.app.app_context():
        assert service._parse_iso(service.get_account().AfterReceivedAt) is not None


# --------------------------------------------------------------------------
# States that stop a sync
# --------------------------------------------------------------------------
@pytest.mark.parametrize("change, detail", [
    ({"Enabled": False}, "paused"),
    ({"NeedsReconnect": True}, "reconnected"),
    ({"TokenJson": None}, "not connected"),
])
def test_sync_blocked_states(mailbox, change, detail):
    from vim.outlook import service
    from vim_database.database import db

    with mailbox.app.app_context():
        row = service.get_account()
        for k, v in change.items():
            setattr(row, k, v)
        db.session.commit()
    mailbox.graph.add(received=T0)
    summary = mailbox.sync()
    assert detail in summary["detail"]
    assert mailbox.jobs == []
    assert mailbox.graph.calls == []


# --------------------------------------------------------------------------
# 4.3 folders
# --------------------------------------------------------------------------
def test_list_folders(mailbox):
    from vim.outlook import service

    with mailbox.app.app_context():
        folders = service.list_folders()
    assert folders == [
        {"id": "inbox-id", "name": "Inbox"},
        {"id": "archive-id", "name": "Archive"},
        {"id": "vendor-id", "name": "Inbox / Vendor Invoices"},
    ]
