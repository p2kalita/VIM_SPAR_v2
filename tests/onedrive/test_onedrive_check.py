"""Tasks 2.1-2.4: folder check, receipts and poller."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from vim.onedrive import service


def _put(folder, name, data=None):
    (folder / name).write_bytes(data if data is not None else f"%PDF {name}".encode())


def _rows(app):
    from vim_database.models import OneDriveIngestedFile

    with app.app_context():
        return {r.FileName: r for r in OneDriveIngestedFile.query.all()}


def _snapshot(folder):
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir() if p.is_file()}


# --------------------------------------------------------------------------
# 2.1 Listing and readiness
# --------------------------------------------------------------------------
def test_existing_files_imported_in_one_job_and_folder_unchanged(app, folder, started):
    for n in ("a.pdf", "b.PDF", "c.pdf"):
        _put(folder, n)
    before = _snapshot(folder)
    result = service.check_folder(app)
    assert result["ingested"] == 3 and result["error"] is None
    assert [[name for _, name in job] for job in started] == [["a.pdf", "b.PDF", "c.pdf"]]
    assert _snapshot(folder) == before


def test_ignored_items(app, folder, started):
    for n in ("desktop.ini", "archive.zip", "~$list.xlsx"):
        _put(folder, n)
    (folder / "sub").mkdir()
    _put(folder / "sub", "inner.pdf")
    result = service.check_folder(app)
    assert started == [] and _rows(app) == {} and result["waiting"] == []


def test_empty_file_waits_then_imports(app, folder, started):
    _put(folder, "a.pdf", b"")
    assert [n for n, _ in service.check_folder(app)["waiting"]] == ["a.pdf"]
    assert _rows(app) == {}
    _put(folder, "a.pdf")
    assert service.check_folder(app)["ingested"] == 1


def test_changing_file_waits(app, folder, started, monkeypatch):
    _put(folder, "a.pdf")
    grow = SimpleNamespace(sleep=lambda s: _put(folder, "a.pdf", b"%PDF much longer content"))
    monkeypatch.setattr(service, "time", grow)
    assert service.check_folder(app)["waiting"] == [("a.pdf", "Still syncing.")]
    monkeypatch.setattr(service, "time", SimpleNamespace(sleep=lambda s: None))
    assert service.check_folder(app)["ingested"] == 1


def test_unreadable_file_does_not_stop_others(app, folder, started, monkeypatch):
    _put(folder, "a.pdf")
    _put(folder, "b.pdf")
    real = Path.read_bytes

    def read(self):
        if self.name == "a.pdf":
            raise OSError("The cloud file provider is not running")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read)
    result = service.check_folder(app)
    assert result["ingested"] == 1
    assert [n for n, _ in result["waiting"]] == ["a.pdf"]
    assert set(_rows(app)) == {"b.pdf"}


def test_missing_folder(app, folder, started, monkeypatch):
    monkeypatch.setenv("ONEDRIVE_FOLDER", str(folder / "nope"))
    assert "Cannot read the folder" in service.check_folder(app)["error"]


# --------------------------------------------------------------------------
# 2.2 Import rules
# --------------------------------------------------------------------------
def test_second_check_imports_only_new_files(app, folder, started):
    _put(folder, "a.pdf")
    service.check_folder(app)
    _put(folder, "b.pdf")
    service.check_folder(app)
    assert [[name for _, name in job] for job in started] == [["a.pdf"], ["b.pdf"]]


def test_same_content_skipped_across_and_within_checks(app, folder, started):
    _put(folder, "20261201-044500123_invoice.pdf", b"%PDF same")
    service.check_folder(app)
    _put(folder, "20261201-044600123_invoice.pdf", b"%PDF same")
    _put(folder, "x1.pdf", b"%PDF twin")
    _put(folder, "x2.pdf", b"%PDF twin")
    result = service.check_folder(app)
    assert (result["ingested"], result["skipped"]) == (1, 2)
    rows = _rows(app)
    assert "20261201-044500123_invoice.pdf" in rows["20261201-044600123_invoice.pdf"].Detail
    assert rows["x2.pdf"].Detail == "Same content as x1.pdf."


def test_same_original_name_different_content(app, folder, started):
    _put(folder, "20261201-044500123_invoice.pdf", b"%PDF one")
    _put(folder, "20261201-044600123_invoice.pdf", b"%PDF two")
    assert service.check_folder(app)["ingested"] == 2


def test_oversized_file_skipped(app, folder, started, monkeypatch):
    monkeypatch.setattr(service, "MAX_FILE_BYTES", 10)
    _put(folder, "big.pdf", b"x" * 11)
    assert service.check_folder(app)["skipped"] == 1
    assert _rows(app)["big.pdf"].Detail == "Over 25 MB."
    assert started == []


def test_backlog_over_three_checks(app, folder, started):
    for i in range(50):
        _put(folder, f"{i:03d}.pdf")
    counts = [service.check_folder(app)["ingested"] for _ in range(4)]
    assert counts == [20, 20, 10, 0]
    assert [name for job in started for _, name in job] == [f"{i:03d}.pdf" for i in range(50)]


def test_missing_api_key_records_nothing(app, folder, started, monkeypatch):
    from vim.extraction import config as extraction_config

    def fail(app=None):
        raise EnvironmentError("GROQ_API_KEY is not set.")

    _put(folder, "a.pdf")
    with monkeypatch.context() as m:
        m.setattr(extraction_config, "validate", fail)
        assert "GROQ_API_KEY" in service.check_folder(app)["error"]
    assert _rows(app) == {} and started == []
    assert service.check_folder(app)["ingested"] == 1


def test_failed_commit_starts_no_job_and_retries(app, folder, started, tmp_path, monkeypatch):
    from vim_database.database import db

    _put(folder, "a.pdf")

    def fail():
        raise RuntimeError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(db.session, "commit", fail)
        assert "locked" in service.check_folder(app)["error"]
    assert started == [] and list((tmp_path / "uploads").iterdir()) == []
    assert service.check_folder(app)["ingested"] == 1
    assert len(started) == 1


def test_overlapping_check_refused(app, folder, started):
    _put(folder, "a.pdf")
    with service._check_lock:
        assert service.check_folder(app)["error"] == "A check is already running."
    assert started == [] and service.last_check() is None


# --------------------------------------------------------------------------
# 2.3 Received date
# --------------------------------------------------------------------------
def test_invoice_gets_onedrive_source_and_ist_date(app, folder, started):
    from vim.extraction.load import _set_received_and_due
    from vim_database.models import Invoice

    _put(folder, "20251130-200000000_invoice.pdf")
    service.check_folder(app)
    saved_path = started[0][0][0]
    with app.app_context():
        invoice = Invoice()
        _set_received_and_due(invoice, None, str(saved_path))
        assert invoice.ReceivedSource == "onedrive"
        assert invoice.ReceivedDate == date(2025, 12, 1)


# --------------------------------------------------------------------------
# 2.4 Poller
# --------------------------------------------------------------------------
def test_poller_idle_without_folder(app, folder, started, monkeypatch):
    from vim.onedrive import poller

    _put(folder, "a.pdf")
    monkeypatch.setenv("ONEDRIVE_FOLDER", "")
    assert poller.poll_once(app) is None and started == []


def test_poller_checks_configured_folder(app, folder, started):
    from vim.onedrive import poller

    _put(folder, "a.pdf")
    assert poller.poll_once(app)["ingested"] == 1


def test_start_poller_once(app, monkeypatch):
    from vim.onedrive import poller

    names = []

    class FakeThread:
        def __init__(self, **kwargs):
            names.append(kwargs["name"])

        def start(self):
            pass

    monkeypatch.setattr(poller, "_started", False)
    monkeypatch.setattr(poller, "threading", SimpleNamespace(Thread=FakeThread))
    assert poller.start_poller(app) is True
    assert poller.start_poller(app) is False
    assert names == ["onedrive-poller"]
