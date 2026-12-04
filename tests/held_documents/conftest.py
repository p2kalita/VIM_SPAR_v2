"""
Isolated test app for resolving held documents.

Never calls app.create_app(): that binds the real instance/vim_database.sqlite
and starts the pollers. Each test gets its own temporary SQLite file, upload
folder and enriched.json. Extraction and validation never run for real.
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

REAL_FILES = [ROOT / "instance" / "vim_database.sqlite", ROOT / "output" / "enriched.json"]


def _build_app(db_file: Path) -> Flask:
    from vim_database.database import configure_sqlite, db

    app = Flask(
        "vim_held_documents_test",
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
def _real_files_untouched():
    """Fail the run if anything wrote to the real database or enriched.json."""
    def stamps():
        return [p.stat().st_mtime_ns if p.exists() else None for p in REAL_FILES]

    before = stamps()
    yield
    assert stamps() == before, "real VIM data changed during the tests (is VIM running?)"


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
def held(app, tmp_path, monkeypatch):
    """held(reason, vendor=..., name=...) creates a pending document and returns its id."""
    from vim.extraction import config, json_store
    from vim.extraction.service import _hold_as_rejected

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(config, "validate", lambda app=None: None)
    monkeypatch.setattr(config, "UPLOAD_DIR", uploads)
    monkeypatch.setattr(json_store, "ENRICHED_PATH", tmp_path / "enriched.json")

    def make(reason, *, vendor="K-PowerNet LLC", name="1.jpeg", number="INV-1"):
        path = uploads / f"stored_{name}"
        path.write_bytes(b"file content")
        with app.app_context():
            from vim_database.models import RejectedDocument

            _hold_as_rejected({
                "file_name": name, "stored_file_name": path.name, "file_path": str(path),
                "vendor_name": vendor, "invoice_number": number, "total_due": 10.0,
                "currency": "USD", "status": reason, "line_items": [],
            }, reason)
            return RejectedDocument.query.filter_by(StoredFileName=path.name).one().RejectionID

    return make


@pytest.fixture
def validated(monkeypatch):
    """Validation replaced: the invoice ids it was asked to validate."""
    import importlib

    module = importlib.import_module("vim.validation_setup.validation.run_validation")
    calls = []
    monkeypatch.setattr(module, "run_validation", lambda invoice_ids=None: calls.extend(invoice_ids))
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
