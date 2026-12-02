from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REAL_DB = ROOT / "instance" / "vim_database.sqlite"


def test_app_uses_temp_database(app):
    uri = app.config["SQLALCHEMY_DATABASE_URI"]
    assert str(REAL_DB) not in uri
    assert Path(uri.replace("sqlite:///", "")).name == "test.sqlite"


def test_existing_tables_created(ctx):
    from sqlalchemy import inspect
    from vim_database.database import db

    tables = set(inspect(db.engine).get_table_names())
    assert {"outlook_ingested_message", "invoice_document", "rejected_document"} <= tables
