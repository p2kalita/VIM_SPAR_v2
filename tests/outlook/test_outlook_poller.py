"""Task 4.4: background poller."""

from __future__ import annotations

import pytest

import outlook_fakes as fk


@pytest.fixture
def graph(outlook_env, monkeypatch):
    from vim.outlook import service

    fk.install_msal(monkeypatch)
    g = fk.FakeGraph()
    monkeypatch.setattr(service, "_http_get", g.get)
    return g


@pytest.mark.parametrize("kwargs", [
    {"needs_reconnect": True},
    {"enabled": False},
])
def test_no_graph_calls_when_not_ready(app, graph, kwargs):
    from vim.outlook import poller

    with app.app_context():
        fk.connect_account(**kwargs)
    summary, wait = poller.poll_once(app)
    assert summary is None
    assert graph.calls == []
    assert wait == 60


def test_not_connected_does_nothing(app, graph):
    from vim.outlook import poller

    summary, _ = poller.poll_once(app)
    assert summary is None and graph.calls == []


def test_connected_account_is_synced_with_its_interval(app, graph):
    from vim.outlook import poller
    from vim_database.database import db

    with app.app_context():
        row = fk.connect_account()
        row.PollSeconds = 120
        db.session.commit()
    summary, wait = poller.poll_once(app)
    assert summary is not None and summary["errors"] == 0
    assert wait == 120
    assert any("/messages" in c for c in graph.calls)


def test_start_poller_is_idempotent(app, monkeypatch):
    from vim.outlook import poller

    started = []

    class FakeThread:
        def __init__(self, **kwargs):
            started.append(kwargs["name"])

        def start(self):
            pass

    monkeypatch.setattr(poller, "_started", False)
    monkeypatch.setattr(poller.threading, "Thread", FakeThread)
    assert poller.start_poller(app) is True
    assert poller.start_poller(app) is False
    assert started == ["outlook-poller"]
