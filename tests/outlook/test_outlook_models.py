"""Task 3.1: Outlook tables."""

from __future__ import annotations

import pytest


def test_tables_created(ctx):
    from sqlalchemy import inspect
    from vim_database.database import db

    tables = set(inspect(db.engine).get_table_names())
    assert {"outlook_account", "outlook_ingested_message"} <= tables


def test_internet_message_id_unique(ctx):
    from sqlalchemy.exc import IntegrityError
    from vim_database.database import db
    from vim_database.models import OutlookIngestedMessage

    db.session.add(OutlookIngestedMessage(InternetMessageId="<a@x>", Status="ingested"))
    db.session.commit()
    db.session.add(OutlookIngestedMessage(InternetMessageId="<a@x>", Status="ingested"))
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()


def test_account_defaults(ctx):
    from vim_database.database import db
    from vim_database.models import OutlookAccount

    row = OutlookAccount(Email="ap@company.test")
    db.session.add(row)
    db.session.commit()
    assert row.Enabled is True
    assert row.NeedsReconnect is False
    assert row.PollSeconds == 60
