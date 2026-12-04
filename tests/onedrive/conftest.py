"""
Isolated test app for vim.onedrive (OneDrive folder ingest).

Never calls app.create_app(): that binds the real instance/vim_database.sqlite
and starts the pollers. Each test gets its own temporary SQLite file and
synced folder.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Keep every background thread out of tests.
os.environ.setdefault("GMAIL_TRACKING", "0")
os.environ.setdefault("OUTLOOK_TRACKING", "0")

REAL_DB = ROOT / "instance" / "vim_database.sqlite"


def _build_app(db_file: Path) -> Flask:
    from vim_database.database import configure_sqlite, db

    app = Flask(
        "vim_onedrive_test",
        root_path=str(ROOT),
        template_folder=str(ROOT / "templates"),
        static_folder=str(ROOT / "static"),
    )
    app.secret_key = "test-secret"
    app.config["TESTING"] = True
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_file}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    configure_sqlite(app)
    db.init_app(app)

    with app.app_context():
        import vim_database.models  # noqa: F401
        from vim.gmail_tracking import init_gmail_tracking
        from vim.outlook_tracking import init_outlook_tracking
        from vim.rbac import Permission, has_permission
        from vim.vim_controller import register_routes

        register_routes(app)

        @app.context_processor
        def inject_rbac():
            from flask import session

            role = session.get("role", "")
            return {
                "can": lambda perm: has_permission(role, perm),
                "Permission": Permission,
            }

        # The admin layout links to both tracking pages.
        init_gmail_tracking(app)
        init_outlook_tracking(app)
        db.create_all()
    return app


@pytest.fixture(scope="session", autouse=True)
def _real_db_untouched():
    """Fail the run if anything wrote to the real application database."""
    before = REAL_DB.stat().st_mtime_ns if REAL_DB.exists() else None
    yield
    after = REAL_DB.stat().st_mtime_ns if REAL_DB.exists() else None
    assert before == after, "tests modified instance/vim_database.sqlite"


@pytest.fixture
def app(tmp_path):
    app = _build_app(tmp_path / "test.sqlite")
    yield app
    from vim_database.database import db

    with app.app_context():
        db.session.remove()
        db.engine.dispose()


@pytest.fixture
def ctx(app):
    """An active app context for direct model / service calls."""
    with app.app_context():
        yield app


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """An empty synced folder, configured as ONEDRIVE_FOLDER."""
    path = tmp_path / "OneDrive - Company" / "VIM-Invoices"
    path.mkdir(parents=True)
    monkeypatch.setattr("vim.onedrive.service._reload_env", lambda: None)
    monkeypatch.setenv("ONEDRIVE_FOLDER", str(path))
    monkeypatch.delenv("ONEDRIVE_POLL_SECONDS", raising=False)
    return path


@pytest.fixture
def started(folder, tmp_path, monkeypatch):
    """Extraction replaced: returns the jobs that would have started."""
    from vim.extraction import config as extraction_config
    from vim.extraction import jobs
    from vim.onedrive import service

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(extraction_config, "validate", lambda app=None: None)
    monkeypatch.setattr(extraction_config, "UPLOAD_DIR", uploads)
    monkeypatch.setattr(service, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(service, "_last_check", None)
    calls = []
    monkeypatch.setattr(jobs, "start_job", lambda app, job_id, staged: calls.append(staged))
    return calls


def _client(app, role: str):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = 1
        sess["role"] = role
        sess["username"] = f"test-{role}"
    return client


@pytest.fixture
def admin_client(app):
    return _client(app, "admin")


@pytest.fixture
def user_client(app):
    return _client(app, "vendor")
