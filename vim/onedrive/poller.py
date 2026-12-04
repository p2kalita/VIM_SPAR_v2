"""Background OneDrive folder poller. Starts once per process."""

from __future__ import annotations

import threading
import time

from vim_logger import get_logger

logger = get_logger("vim.onedrive.poller")

_started = False
_lock = threading.Lock()


def start_poller(app) -> bool:
    """Start the poller thread once. Returns True if this call started it."""
    global _started
    with _lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, args=(app,), name="onedrive-poller", daemon=True).start()
    logger.info("[ONEDRIVE] Poller started")
    return True


def poll_once(app) -> dict | None:
    """One check, or None while no folder is configured."""
    from vim.onedrive.service import check_folder, configured_folder

    return check_folder(app) if configured_folder() else None


def _loop(app) -> None:
    from vim.onedrive.service import poll_seconds

    while True:
        started = time.time()
        wait = 60
        try:
            wait = poll_seconds()
            poll_once(app)
        except Exception:
            logger.exception("[ONEDRIVE] Poller cycle failed")
        time.sleep(max(1.0, wait - (time.time() - started)))
