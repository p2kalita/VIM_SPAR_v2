"""Tasks 1.1-1.3: harness, table, settings and file name parsing."""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy.exc import IntegrityError

from vim.onedrive import service

NOW = datetime(2026, 12, 3, 12, 0)


@pytest.fixture
def at_noon(monkeypatch):
    monkeypatch.setattr(service, "get_ist_now", lambda: NOW)


def test_harness_uses_temporary_database(ctx, tmp_path):
    assert str(tmp_path) in ctx.config["SQLALCHEMY_DATABASE_URI"]


def test_file_name_is_unique(ctx):
    from vim_database.database import db
    from vim_database.models import OneDriveIngestedFile

    db.session.add(OneDriveIngestedFile(FileName="a.pdf"))
    db.session.commit()
    db.session.add(OneDriveIngestedFile(FileName="a.pdf"))
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def test_folder_setting(folder, monkeypatch):
    assert service.configured_folder() == folder
    monkeypatch.setenv("ONEDRIVE_FOLDER", "  ")
    assert service.configured_folder() is None


@pytest.mark.parametrize("value, expected", [
    ("5", 30), ("120", 120), ("9999", 3600), ("", 60), ("abc", 60),
])
def test_poll_seconds_limits(folder, monkeypatch, value, expected):
    monkeypatch.setenv("ONEDRIVE_POLL_SECONDS", value)
    assert service.poll_seconds() == expected


@pytest.mark.parametrize("name, expected", [
    ("20261201-044500123_invoice.pdf", datetime(2026, 12, 1, 10, 15, 0, 123000)),
    ("20261130-200000000_invoice.pdf", datetime(2026, 12, 1, 1, 30)),   # after midnight IST
    ("invoice.pdf", NOW),
    ("20261399-999999999_invoice.pdf", NOW),                            # not a real time
    ("20270101-000000000_invoice.pdf", NOW),                            # in the future
])
def test_received_at(at_noon, name, expected):
    assert service.received_at(name) == expected


@pytest.mark.parametrize("name, expected", [
    ("20261201-044500123_invoice 7.pdf", "invoice 7.pdf"),
    ("invoice.pdf", "invoice.pdf"),
    ("20261201-044500123_請求書.pdf", "invoice.pdf"),
    ("x" * 240 + ".pdf", "x" * 150 + ".pdf"),
])
def test_display_name(name, expected):
    assert service.display_name(name) == expected
