"""
Import invoice files from a OneDrive-synced folder into the same extraction
jobs as Gmail, Outlook and manual upload.

Read-only: nothing here creates, changes, moves or deletes files in the folder.
See vim/onedrive/README.md for setup.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from werkzeug.utils import secure_filename

from vim.extraction import config as extraction_config
from vim.timezone import IST, get_ist_now
from vim_logger import get_logger

logger = get_logger("vim.onedrive")

# Power Automate saves files as <UTC yyyyMMdd-HHmmssfff>_<original name>.
_STAMPED_NAME = re.compile(r"^(\d{8}-\d{9})_(.+)$")
_MAX_STEM = 150

MAX_FILES_PER_CHECK = 20
MAX_FILE_BYTES = 25 * 1024 * 1024
SETTLE_SECONDS = 2

_check_lock = threading.Lock()
_last_check: dict | None = None


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
def _reload_env() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(extraction_config.ENV_PATH, override=True)
    except Exception:
        pass


def configured_folder() -> Path | None:
    """The folder to import from, or None when the feature is off."""
    _reload_env()
    value = (os.getenv("ONEDRIVE_FOLDER") or "").strip()
    return Path(value) if value else None


def poll_seconds() -> int:
    _reload_env()
    try:
        return max(30, min(int((os.getenv("ONEDRIVE_POLL_SECONDS") or "60").strip()), 3600))
    except ValueError:
        return 60


# --------------------------------------------------------------------------
# File names
# --------------------------------------------------------------------------
def received_at(file_name: str) -> datetime:
    """When the file reached us (naive IST): its time stamp, else now."""
    now = get_ist_now()
    match = _STAMPED_NAME.match(file_name)
    if not match:
        return now
    try:
        utc = datetime.strptime(match.group(1), "%Y%m%d-%H%M%S%f").replace(tzinfo=timezone.utc)
    except ValueError:
        return now
    stamped = utc.astimezone(IST).replace(tzinfo=None)
    return stamped if stamped <= now else now


def display_name(file_name: str) -> str:
    """The original attachment name, safe for staging."""
    match = _STAMPED_NAME.match(file_name)
    name = match.group(2) if match else file_name
    ext = Path(name).suffix
    # secure_filename() drops non-Latin characters, which can lose the extension.
    if not Path(secure_filename(name)).suffix:
        return f"invoice{ext}"
    return f"{Path(name).stem[:_MAX_STEM]}{ext}"


# --------------------------------------------------------------------------
# Folder check
# --------------------------------------------------------------------------
def last_check() -> dict | None:
    """Result of the latest finished check since VIM started."""
    return _last_check


def check_folder(app) -> dict:
    """Import new files. Returns counts, waiting files and any error."""
    global _last_check
    result = {"at": get_ist_now(), "ingested": 0, "skipped": 0, "waiting": [], "error": None}
    if not _check_lock.acquire(blocking=False):
        result["error"] = "A check is already running."
        return result
    try:
        with app.app_context():
            try:
                _import_new_files(app, result)
            except Exception as e:
                logger.exception("[ONEDRIVE] Check failed")
                result["error"] = " ".join(str(e).split())[:500]
        _last_check = result
        return result
    finally:
        _check_lock.release()


def _candidates(folder: Path) -> list[Path]:
    """Supported files directly inside the folder, in name order."""
    return sorted(
        (p for p in folder.iterdir()
         if p.suffix.lower() in extraction_config.SUPPORTED_EXTENSIONS
         and not p.name.startswith("~$")
         and p.is_file()),
        key=lambda p: p.name,
    )


def _fingerprint(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _read_when_ready(path: Path, before) -> tuple[bytes | None, str | None]:
    """(content, None) when the file is complete, else (None, why it must wait)."""
    now = _fingerprint(path)
    if now is None:
        return None, "Cannot be read yet."
    if now != before:
        return None, "Still syncing."
    if now[0] == 0:
        return None, "Empty so far."
    try:
        data = path.read_bytes()
    except OSError as e:
        logger.warning("[ONEDRIVE] Cannot read %s yet: %s", path.name, e)
        return None, "Locked, or not downloaded to this machine yet. Check that OneDrive is running."
    if len(data) != now[0]:
        return None, "Still syncing."
    return data, None


def _import_new_files(app, result: dict) -> None:
    from vim.extraction import jobs
    from vim.extraction import service as extraction_service
    from vim.extraction.receipts import SOURCE_ONEDRIVE, record_receipts
    from vim_database.database import db, write_lock
    from vim_database.models import OneDriveIngestedFile

    folder = configured_folder()
    if folder is None:
        result["error"] = "ONEDRIVE_FOLDER is not set."
        return
    try:
        files = _candidates(folder)
    except OSError as e:
        logger.warning("[ONEDRIVE] Cannot read folder %s: %s", folder, e)
        result["error"] = f"Cannot read the folder {folder}."
        return

    known = OneDriveIngestedFile.query.with_entities(
        OneDriveIngestedFile.FileName, OneDriveIngestedFile.ContentHash, OneDriveIngestedFile.Status
    ).all()
    seen_names = {name for name, _, _ in known}
    imported = {digest: name for name, digest, status in known if status == "ingested"}
    files = [p for p in files if p.name not in seen_names]
    if not files:
        return

    # Missing API keys would fail every file, so stop before recording anything.
    extraction_config.validate()

    before = {p: _fingerprint(p) for p in files}
    time.sleep(SETTLE_SECONDS)

    rows, staged, receipts = [], [], []
    for path in files:
        if len(staged) >= MAX_FILES_PER_CHECK:
            break
        if before[path] and before[path][0] > MAX_FILE_BYTES:
            rows.append(OneDriveIngestedFile(
                FileName=path.name, Status="skipped", Detail="Over 25 MB."))
            continue

        data, reason = _read_when_ready(path, before[path])
        if data is None:
            result["waiting"].append((path.name, reason))
            continue

        digest = hashlib.sha256(data).hexdigest()
        if digest in imported:
            rows.append(OneDriveIngestedFile(
                FileName=path.name, ContentHash=digest, Status="skipped",
                Detail=f"Same content as {imported[digest]}."))
            continue

        try:
            saved_path, name = extraction_service.stage_bytes(display_name(path.name), data)
        except (OSError, ValueError) as e:
            logger.error("[ONEDRIVE] Could not stage %s: %s", path.name, e)
            result["waiting"].append((path.name, f"Could not be copied: {e}"[:300]))
            continue
        imported[digest] = path.name
        staged.append((saved_path, name))
        receipts.append((saved_path, received_at(path.name)))
        rows.append(OneDriveIngestedFile(
            FileName=path.name, ContentHash=digest, Status="ingested",
            StoredFileName=saved_path.name, StoragePath=str(saved_path)))

    if not rows:
        return

    # Rows are committed before the job starts: if the commit fails, the files
    # are tried again instead of being extracted on every check.
    job_id = jobs.create_job(staged) if staged else None
    try:
        with write_lock:
            for row in rows:
                if row.Status == "ingested":
                    row.JobID = job_id
            db.session.add_all(rows)
            db.session.commit()
    except Exception:
        db.session.rollback()
        for saved_path, _ in staged:
            saved_path.unlink(missing_ok=True)   # VIM's copy, not the synced file
        raise

    result["ingested"] = len(staged)
    result["skipped"] = len(rows) - len(staged)
    if staged:
        for saved_path, when in receipts:
            record_receipts([saved_path], source=SOURCE_ONEDRIVE, received_at=when)
        jobs.start_job(app, job_id, staged)
        logger.info("[ONEDRIVE] Imported %d file(s) job=%s", len(staged), job_id)


# --------------------------------------------------------------------------
# Recent files
# --------------------------------------------------------------------------
def recent_files(limit: int = 50) -> list[dict]:
    """Latest files, newest first, with what has become of each one."""
    from vim.extraction import jobs
    from vim.extraction.resolve import continue_action
    from vim.outlook_tracking import outcomes
    from vim_database.models import OneDriveIngestedFile

    rows = (
        OneDriveIngestedFile.query
        .order_by(OneDriveIngestedFile.IngestID.desc())
        .limit(limit)
        .all()
    )
    # Read before the lookups, so a job finishing meanwhile is not a false "No invoice".
    running = set()
    for job_id in {r.JobID for r in rows if r.JobID}:
        job = jobs.get_job(job_id)
        if job and job["status"] == "running":
            running.add(job_id)
    invoices = outcomes._invoice_documents_for(rows)
    rejections = outcomes._rejections_for(rows)

    items = []
    for row in rows:
        item = {"file": row, "detail": row.Detail, "invoice_id": None, "rejection_id": None}
        if row.Status == "skipped":
            item["label"] = "Skipped"
        elif row.StoredFileName in invoices:
            item["label"] = "Processed"
            item["invoice_id"] = invoices[row.StoredFileName].InvoiceID
        elif row.StoredFileName in rejections:
            rejection = rejections[row.StoredFileName]
            item["label"] = outcomes.LABELS[outcomes._state_from_rejection(rejection)]
            item["rejection_id"] = rejection.RejectionID
            item["can_resolve"] = continue_action(rejection) is not None
            item["detail"] = rejection.ClassifierReason
        elif row.JobID in running:
            item["label"] = "In progress"
        else:
            item["label"] = "No invoice"
            item["detail"] = "No invoice was created. Upload this file by hand."
        items.append(item)
    return items
