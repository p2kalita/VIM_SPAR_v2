from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REAL_DB = ROOT / "instance" / "vim_database.sqlite"


def test_app_uses_temp_database(app):
    uri = app.config["SQLALCHEMY_DATABASE_URI"]
    assert str(REAL_DB) not in uri
    assert Path(uri.replace("sqlite:///", "")).name == "test.sqlite"


def test_pollers_disabled_for_tests():
    import os

    assert os.environ["OUTLOOK_POLLING"] == "0"
    assert os.environ["OUTLOOK_TRACKING"] == "0"
