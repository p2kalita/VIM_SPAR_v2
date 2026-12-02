"""Background Outlook poller. Starts once per process and feeds the ingest pipeline."""

from __future__ import annotations

import threading
import time

from vim_logger import get_logger

logger = get_logger("vim.outlook.poller")

_started = False
_lock = threading.Lock()


def start_poller(app) -> bool:
    """Start the poller thread once. Returns True if this call started it."""
    global _started
    with _lock:
        if _started:
            return False
        _started = True
    thread = threading.Thread(target=_loop, args=(app,), name="outlook-poller", daemon=True)
    thread.start()
    logger.info("[OUTLOOK] Poller started")
    return True


def poll_once(app) -> tuple[dict | None, int]:
    """One cycle: sync if the account is connected and enabled. Returns (summary, wait)."""
    from vim.outlook.service import (
        STATE_CONNECTED,
        clamp_poll_seconds,
        connection_state,
        default_poll_seconds,
        get_account,
        sync_inbox,
    )

    wait = default_poll_seconds()
    with app.app_context():
        row = get_account()
        if row and row.PollSeconds:
            wait = clamp_poll_seconds(row.PollSeconds)
        # Not connected, paused, or waiting for a reconnect: no Graph calls.
        ready = connection_state(row) == STATE_CONNECTED
    if not ready:
        return None, wait
    logger.info("[OUTLOOK] Poller checking mailbox")
    summary = sync_inbox(app)
    logger.info(
        "[OUTLOOK] Poller check finished ingested=%s skipped=%s errors=%s",
        summary.get("ingested"), summary.get("skipped"), summary.get("errors"),
    )
    return summary, wait


def _loop(app) -> None:
    logger.info("[OUTLOOK] Poller loop running")
    while True:
        started = time.time()
        wait = 60
        try:
            _, wait = poll_once(app)
        except Exception:
            logger.exception("[OUTLOOK] Poller cycle failed")
        time.sleep(max(1.0, wait - (time.time() - started)))
