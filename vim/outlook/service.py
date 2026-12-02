"""
Connect a Microsoft 365 (Outlook) mailbox and turn invoice attachments into
extraction jobs - the Outlook counterpart of vim/gmail/service.py.

Auth: MSAL authorization-code flow, delegated Mail.Read on the signed-in
user's own mailbox. The MSAL token cache is stored in OutlookAccount.TokenJson.
Graph: plain HTTPS calls (see _graph). Read-only: nothing here changes mail.

Sync: oldest-first, at most PAGE_SIZE messages per check, watermark
(AfterReceivedAt) advanced after each message is recorded, de-duplicated on
internetMessageId. See openspec/changes/add-outlook-ingest/design.md (D4-D6).
"""

from __future__ import annotations

import mimetypes
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from vim.extraction import config as extraction_config
from vim.timezone import get_ist_now
from vim_logger import get_logger

logger = get_logger("vim.outlook")

# MSAL adds openid, profile and offline_access itself.
SCOPES = ["Mail.Read", "User.Read"]
GRAPH_URL = "https://graph.microsoft.com/v1.0"

PAGE_SIZE = 50
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
_MIN_IMAGE_BYTES = 20 * 1024
_MAX_DUPLICATE_PAGES = 5
_HTTP_TIMEOUT = 30
_MAX_RETRY_AFTER_SECONDS = 10
_SENDER_FILTER_MAX = 1000

_ingest_lock = threading.Lock()

REQUIRED_SETTINGS = ("OUTLOOK_CLIENT_ID", "OUTLOOK_CLIENT_SECRET", "OUTLOOK_TENANT_ID")

REASON_SIGNIN_EXPIRED = "Microsoft sign-in expired or was revoked. Reconnect Outlook."
REASON_SECRET = (
    "The client secret is invalid or expired. Renew OUTLOOK_CLIENT_SECRET in .env, "
    "restart the server, then reconnect Outlook."
)
REASON_CONSENT = (
    "Admin consent is required. Ask IT to grant consent for Mail.Read on the "
    "VIM Outlook app registration, then connect again."
)
REASON_FORBIDDEN = (
    "Microsoft refused access to the mailbox (403). Check that Mail.Read is granted "
    "on the app registration."
)


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------
class OutlookAuthError(Exception):
    """Microsoft rejected the stored sign-in or app credentials: needs reconnect."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class OutlookConnectError(Exception):
    """Connecting failed (cancelled, consent, misconfiguration)."""


class OutlookGraphError(Exception):
    """A Graph request failed. temporary=True means the next check should retry."""

    def __init__(self, status: int | None, message: str, *, temporary: bool = False):
        super().__init__(message)
        self.status = status
        self.temporary = temporary


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
def _reload_env() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(extraction_config.ENV_PATH, override=True)
    except Exception:
        pass


def _setting(name: str) -> str:
    return (os.getenv(name) or "").strip()


def missing_settings() -> list[str]:
    """Names of required .env settings that are empty."""
    _reload_env()
    return [name for name in REQUIRED_SETTINGS if not _setting(name)]


def oauth_configured() -> bool:
    return not missing_settings()


def client_id() -> str:
    _reload_env()
    return _setting("OUTLOOK_CLIENT_ID")


def client_secret() -> str:
    _reload_env()
    return _setting("OUTLOOK_CLIENT_SECRET")


def tenant_id() -> str:
    _reload_env()
    return _setting("OUTLOOK_TENANT_ID")


def redirect_uri_from_request() -> str:
    configured = _setting("OUTLOOK_REDIRECT_URI")
    if configured:
        return configured
    from flask import url_for

    return url_for("admin_outlook_callback", _external=True)


def clamp_poll_seconds(value) -> int:
    try:
        return max(30, min(int(value), 3600))
    except (TypeError, ValueError):
        return 60


def default_poll_seconds() -> int:
    raw = _setting("OUTLOOK_POLL_SECONDS")
    return clamp_poll_seconds(raw) if raw else 60


# --------------------------------------------------------------------------
# Time helpers (watermark is ISO-8601 UTC, second precision)
# --------------------------------------------------------------------------
def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# Error wording
# --------------------------------------------------------------------------
def _error_text(error) -> str:
    if isinstance(error, dict):
        return f"{error.get('error', '')}: {error.get('error_description', '')}"
    return str(error or "")


def friendly_auth_error(error) -> str:
    """Plain-language reason for an MSAL / Entra error (dict or text)."""
    text = _error_text(error)
    low = text.lower()
    if "aadsts7000222" in low or "aadsts7000215" in low or "invalid_client" in low:
        return REASON_SECRET
    if any(code in low for code in ("aadsts65001", "aadsts90094", "aadsts90095", "consent")):
        return REASON_CONSENT
    if "aadsts50011" in low or "redirect_uri" in low or "redirect uri" in low:
        return (
            "Redirect URI mismatch. Add this server's callback URL to the app "
            "registration's Web redirect URIs, then connect again."
        )
    if "aadsts700016" in low:
        return "OUTLOOK_CLIENT_ID was not found in this tenant. Check the client id and tenant id."
    if "aadsts90002" in low or "aadsts90023" in low:
        return "OUTLOOK_TENANT_ID is not a valid tenant. Check the tenant id."
    if "access_denied" in low or "user canceled" in low or "user cancelled" in low:
        return "Microsoft sign-in was cancelled or access was denied."
    if "invalid_grant" in low or "interaction_required" in low or "aadsts50173" in low:
        return REASON_SIGNIN_EXPIRED
    return " ".join(text.split())[:500]


def _is_secret_or_grant_error(error) -> bool:
    low = _error_text(error).lower()
    return any(k in low for k in (
        "invalid_client", "aadsts7000222", "aadsts7000215",
        "invalid_grant", "interaction_required", "aadsts50173",
    ))


def friendly_sync_error(error) -> str:
    if isinstance(error, OutlookAuthError):
        return error.reason
    if isinstance(error, OutlookGraphError):
        return str(error)[:500]
    try:
        import requests

        if isinstance(error, requests.RequestException):
            return f"Could not reach Microsoft: {' '.join(str(error).split())}"[:500]
    except ImportError:
        pass
    return " ".join(str(error or "").split())[:500]


# --------------------------------------------------------------------------
# MSAL
# --------------------------------------------------------------------------
def _msal_app(cache=None):
    import msal

    return msal.ConfidentialClientApplication(
        client_id(),
        authority=f"https://login.microsoftonline.com/{tenant_id()}",
        client_credential=client_secret(),
        token_cache=cache,
    )


def _new_cache(serialized: str | None = None):
    import msal

    cache = msal.SerializableTokenCache()
    if serialized:
        cache.deserialize(serialized)
    return cache


def build_auth_flow(redirect_uri: str) -> dict:
    """Start sign-in. Keep the returned dict in the session; redirect to flow['auth_uri']."""
    if not oauth_configured():
        raise OutlookConnectError(
            "Outlook is not configured. Add " + ", ".join(missing_settings()) + " to .env."
        )
    row = get_account()
    kwargs = {"scopes": SCOPES, "redirect_uri": redirect_uri, "prompt": "select_account"}
    if row and row.Email:
        kwargs["login_hint"] = row.Email
    flow = _msal_app().initiate_auth_code_flow(**kwargs)
    if "error" in flow:
        raise OutlookConnectError(friendly_auth_error(flow))
    return flow


def complete_auth_flow(flow: dict, auth_response: dict) -> dict:
    """Finish sign-in. Returns {'token_json', 'email'}; raises OutlookConnectError."""
    if not flow:
        raise OutlookConnectError("Sign-in session expired. Click Connect Outlook again.")
    if auth_response.get("error"):
        raise OutlookConnectError(friendly_auth_error({
            "error": auth_response.get("error"),
            "error_description": auth_response.get("error_description", ""),
        }))
    cache = _new_cache()
    try:
        result = _msal_app(cache).acquire_token_by_auth_code_flow(flow, dict(auth_response))
    except ValueError as e:
        # MSAL raises ValueError on a state mismatch / replayed callback.
        raise OutlookConnectError(
            "Sign-in could not be verified (state mismatch). Click Connect Outlook again."
        ) from e
    if not result or "error" in result:
        raise OutlookConnectError(friendly_auth_error(result or "No token returned."))
    email = _email_for_token(result)
    return {"token_json": cache.serialize(), "email": email}


def _email_for_token(result: dict) -> str:
    token = result.get("access_token")
    if token:
        try:
            me = _graph(token, "/me", {"$select": "mail,userPrincipalName"})
            address = (me.get("mail") or me.get("userPrincipalName") or "").strip()
            if address:
                return address
        except Exception as e:
            logger.warning("[OUTLOOK] Could not read mailbox address: %s", e)
    claims = result.get("id_token_claims") or {}
    return (claims.get("preferred_username") or claims.get("email") or "").strip()


def _access_token(row) -> str:
    """A valid access token for the stored account, refreshing as needed.

    Raises OutlookAuthError when a reconnect is needed, OutlookGraphError
    (temporary) for anything worth retrying on the next check.
    """
    from vim_database.database import db, write_lock

    if not row or not row.TokenJson:
        raise OutlookAuthError(REASON_SIGNIN_EXPIRED)
    cache = _new_cache(row.TokenJson)
    app = _msal_app(cache)
    accounts = app.get_accounts()
    if not accounts:
        raise OutlookAuthError(REASON_SIGNIN_EXPIRED)
    wanted = (row.Email or "").lower()
    account = next(
        (a for a in accounts if (a.get("username") or "").lower() == wanted),
        accounts[0],
    )
    try:
        result = app.acquire_token_silent_with_error(SCOPES, account=account)
    except Exception as e:
        raise OutlookGraphError(None, f"Could not reach Microsoft sign-in: {e}", temporary=True) from e

    if getattr(cache, "has_state_changed", False):
        with write_lock:
            row.TokenJson = cache.serialize()
            db.session.commit()

    if not result:
        raise OutlookAuthError(REASON_SIGNIN_EXPIRED)
    if "error" in result:
        if _is_secret_or_grant_error(result):
            raise OutlookAuthError(friendly_auth_error(result))
        raise OutlookGraphError(None, friendly_auth_error(result), temporary=True)
    return result["access_token"]


# --------------------------------------------------------------------------
# Graph
# --------------------------------------------------------------------------
def _http_get(url: str, *, headers: dict, params: dict | None):
    import requests

    return requests.get(url, headers=headers, params=params, timeout=_HTTP_TIMEOUT)


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _graph(token: str, path: str, params: dict | None = None, *, raw: bool = False):
    """GET a Graph path (or an absolute @odata.nextLink). JSON dict, or bytes if raw."""
    import requests

    url = path if path.startswith("http") else GRAPH_URL + path
    headers = {"Authorization": f"Bearer {token}"}
    retried = False
    while True:
        try:
            resp = _http_get(url, headers=headers, params=params)
        except requests.RequestException as e:
            raise OutlookGraphError(None, f"Could not reach Microsoft Graph: {e}", temporary=True) from e

        status = resp.status_code
        if status in (429, 503, 504):
            try:
                wait = int(resp.headers.get("Retry-After") or 0)
            except ValueError:
                wait = 0
            if not retried and 0 < wait <= _MAX_RETRY_AFTER_SECONDS:
                retried = True
                _sleep(wait)
                continue
            label = "throttled" if status == 429 else "unavailable"
            raise OutlookGraphError(
                status, f"Microsoft Graph is {label} ({status}); will retry on the next check.",
                temporary=True,
            )
        if status == 401:
            raise OutlookAuthError(REASON_SIGNIN_EXPIRED)
        if status == 403:
            raise OutlookGraphError(403, REASON_FORBIDDEN)
        if status >= 500:
            raise OutlookGraphError(status, f"Microsoft Graph error ({status}); will retry.", temporary=True)
        if status >= 400:
            raise OutlookGraphError(status, f"Microsoft Graph request failed ({status}): {_graph_message(resp)}")
        return resp.content if raw else resp.json()


def _graph_message(resp) -> str:
    try:
        err = (resp.json() or {}).get("error") or {}
        return f"{err.get('code', '')} {err.get('message', '')}".strip()[:300]
    except Exception:
        return (getattr(resp, "text", "") or "")[:300]


def _should_abort_sync(error: Exception) -> bool:
    """Errors that must stop the whole sync (and leave the email for next time)."""
    if isinstance(error, OutlookAuthError):
        return True
    if isinstance(error, OutlookGraphError) and (error.temporary or error.status == 403):
        return True
    return False


# --------------------------------------------------------------------------
# Account
# --------------------------------------------------------------------------
def get_account():
    from vim_database.models import OutlookAccount

    return OutlookAccount.query.order_by(OutlookAccount.AccountID.asc()).first()


def is_connected() -> bool:
    row = get_account()
    return bool(row and row.TokenJson)


STATE_NOT_CONNECTED = "not_connected"
STATE_NEEDS_RECONNECT = "needs_reconnect"
STATE_PAUSED = "paused"
STATE_CONNECTED = "connected"


def connection_state(row=None) -> str:
    row = row if row is not None else get_account()
    if not row or not row.TokenJson:
        return STATE_NOT_CONNECTED
    if row.NeedsReconnect:
        return STATE_NEEDS_RECONNECT
    if row.Enabled is False:
        return STATE_PAUSED
    return STATE_CONNECTED


def save_connection(token_json: str, email: str, user_id=None) -> tuple:
    """Store a fresh sign-in. Returns (row, resumed).

    resumed=True when the same mailbox signs in again without having been
    disconnected (e.g. after Needs reconnect): the watermark is kept so mail
    from the gap is ingested. Otherwise mail before now is ignored.
    """
    from vim_database.database import db, write_lock
    from vim_database.models import OutlookAccount

    email = (email or "").strip()
    with write_lock:
        row = OutlookAccount.query.order_by(OutlookAccount.AccountID.asc()).first()
        if row is None:
            row = OutlookAccount()
            db.session.add(row)
        same_mailbox = bool(row.Email and email and row.Email.lower() == email.lower())
        resumed = bool(same_mailbox and row.TokenJson and _parse_iso(row.AfterReceivedAt))
        if not resumed:
            row.AfterReceivedAt = _utc_now_iso()
        if not same_mailbox:
            row.FolderId = None
            row.FolderName = None
        row.Email = email or row.Email
        row.TokenJson = token_json
        row.Enabled = True
        row.NeedsReconnect = False
        row.PollSeconds = row.PollSeconds or default_poll_seconds()
        row.ConnectedAt = get_ist_now()
        row.ConnectedByUserID = user_id
        row.LastError = None
        db.session.commit()
    logger.info(
        "[OUTLOOK] Connected mailbox '%s' (%s)",
        email, "resuming from previous watermark" if resumed else "ignoring mail before now",
    )
    return row, resumed


def disconnect_account() -> None:
    from vim_database.database import db, write_lock

    with write_lock:
        row = get_account()
        if row is None:
            return
        row.TokenJson = None
        row.Enabled = False
        row.NeedsReconnect = False
        row.LastError = None
        db.session.commit()
    logger.info("[OUTLOOK] Disconnected mailbox")


def set_enabled(enabled: bool) -> None:
    from vim_database.database import db, write_lock

    with write_lock:
        row = get_account()
        if row is None:
            return
        row.Enabled = bool(enabled)
        db.session.commit()


def ignore_mail_before_now() -> None:
    from vim_database.database import db, write_lock

    with write_lock:
        row = get_account()
        if row is None:
            return
        row.AfterReceivedAt = _utc_now_iso()
        db.session.commit()
    logger.info("[OUTLOOK] Watermark set to now - older mail will be ignored")


def normalise_sender_filter(text: str | None) -> str | None:
    """Comma / semicolon / newline / space separated addresses -> lower-case lines."""
    seen: list[str] = []
    for part in re.split(r"[\s,;]+", text or ""):
        address = part.strip().lower()
        if address and address not in seen:
            seen.append(address)
    joined = "\n".join(seen)
    if len(joined) > _SENDER_FILTER_MAX:
        raise ValueError(f"The sender list is too long (max {_SENDER_FILTER_MAX} characters).")
    return joined or None


def sender_set(row) -> set[str]:
    return {s for s in (row.SenderFilter or "").split("\n") if s}


def save_settings(*, folder_id=None, folder_name=None, sender_filter=None, poll_seconds=None) -> None:
    """None leaves a field unchanged; folder_id '' means Inbox."""
    from vim_database.database import db, write_lock

    senders = normalise_sender_filter(sender_filter) if sender_filter is not None else None
    with write_lock:
        row = get_account()
        if row is None:
            return
        if folder_id is not None:
            row.FolderId = folder_id.strip() or None
            if row.FolderId:
                row.FolderName = (folder_name or "").strip()[:255] or None
            else:
                row.FolderName = None
        if sender_filter is not None:
            row.SenderFilter = senders
        if poll_seconds is not None:
            row.PollSeconds = clamp_poll_seconds(poll_seconds)
        db.session.commit()


def recent_messages(limit: int = 30):
    from vim_database.models import OutlookIngestedMessage

    return (
        OutlookIngestedMessage.query
        .order_by(OutlookIngestedMessage.CreatedDate.desc(), OutlookIngestedMessage.IngestID.desc())
        .limit(limit)
        .all()
    )


def _mark_sync(error: str | None = None) -> None:
    from vim_database.database import db, write_lock

    with write_lock:
        row = get_account()
        if row is None:
            return
        row.LastSyncAt = get_ist_now()
        row.LastError = (error or "")[:500] or None
        db.session.commit()


def _mark_needs_reconnect(reason: str) -> None:
    from vim_database.database import db, write_lock

    with write_lock:
        row = get_account()
        if row is None:
            return
        row.NeedsReconnect = True
        row.LastSyncAt = get_ist_now()
        row.LastError = (reason or "")[:500] or None
        db.session.commit()
    logger.warning("[OUTLOOK] Needs reconnect: %s", reason)


# --------------------------------------------------------------------------
# Folders
# --------------------------------------------------------------------------
def list_folders(row=None) -> list[dict]:
    """Top-level folders plus Inbox's direct children: [{'id', 'name'}]."""
    row = row if row is not None else get_account()
    token = _access_token(row)
    params = {"$top": "100", "$select": "id,displayName"}
    folders = []
    for item in (_graph(token, "/me/mailFolders", params).get("value") or []):
        folders.append({"id": item.get("id"), "name": item.get("displayName") or ""})
    for item in (_graph(token, "/me/mailFolders/inbox/childFolders", params).get("value") or []):
        folders.append({"id": item.get("id"), "name": f"Inbox / {item.get('displayName') or ''}"})
    return [f for f in folders if f["id"]]


# --------------------------------------------------------------------------
# Attachments
# --------------------------------------------------------------------------
def _attachment_filename(item: dict) -> str:
    name = (item.get("name") or "").strip()
    if name and Path(name).suffix:
        return name
    ext = mimetypes.guess_extension((item.get("contentType") or "").split(";")[0].strip()) or ""
    if ext == ".jpe":
        ext = ".jpg"
    return f"{name or 'attachment'}{ext}"


def _usable_attachment(filename: str, data: bytes) -> bool:
    ext = Path(filename).suffix.lower()
    if ext not in extraction_config.SUPPORTED_EXTENSIONS:
        return False
    if not data or len(data) > MAX_ATTACHMENT_BYTES:
        return False
    if ext in extraction_config.IMAGE_EXTENSIONS and len(data) < _MIN_IMAGE_BYTES:
        return False
    return True


def _download_attachments(token: str, message_id: str) -> tuple[list[tuple[str, bytes]], list[str]]:
    """(usable (filename, bytes) list, names skipped for being over the size limit)."""
    base = f"/me/messages/{quote(message_id, safe='')}/attachments"
    found: list[tuple[str, bytes]] = []
    oversized: list[str] = []
    page = _graph(token, base, {"$select": "id,name,size,contentType,isInline"})
    while True:
        for item in page.get("value") or []:
            if item.get("@odata.type") != "#microsoft.graph.fileAttachment":
                continue   # attached emails and cloud links
            filename = _attachment_filename(item)
            if Path(filename).suffix.lower() not in extraction_config.SUPPORTED_EXTENSIONS:
                continue
            if int(item.get("size") or 0) > MAX_ATTACHMENT_BYTES:
                oversized.append(filename)
                continue
            data = _graph(token, f"{base}/{quote(item.get('id') or '', safe='')}/$value", raw=True)
            if data and len(data) > MAX_ATTACHMENT_BYTES:
                oversized.append(filename)
                continue
            if _usable_attachment(filename, data):
                found.append((filename, data))
        next_link = page.get("@odata.nextLink")
        if not next_link:
            break
        page = _graph(token, next_link)
    return found, oversized


# --------------------------------------------------------------------------
# Ingest records
# --------------------------------------------------------------------------
def _message_key(message: dict) -> str:
    key = (message.get("internetMessageId") or "").strip()
    return key[:512] if key else f"graph:{message.get('id')}"[:512]


def _already_ingested(key: str) -> bool:
    from vim_database.models import OutlookIngestedMessage

    return OutlookIngestedMessage.query.filter_by(InternetMessageId=key).first() is not None


def _advance_watermark_locked(row, received: str | None) -> None:
    new = _parse_iso(received)
    if new is None:
        return
    current = _parse_iso(row.AfterReceivedAt)
    if current is None or new > current:
        row.AfterReceivedAt = _iso(new)


def _record_and_advance(row, message: dict, *, attachment_names, job_id, status, detail):
    """Record one processed email and move the watermark past it, in one commit."""
    from vim_database.database import db, write_lock
    from vim_database.models import OutlookIngestedMessage

    key = _message_key(message)
    sender = ((message.get("from") or {}).get("emailAddress") or {}).get("address") or ""
    with write_lock:
        rec = OutlookIngestedMessage.query.filter_by(InternetMessageId=key).first()
        if rec is None:
            rec = OutlookIngestedMessage(InternetMessageId=key)
            db.session.add(rec)
        rec.GraphMessageId = (message.get("id") or "")[:255] or None
        rec.ConversationId = (message.get("conversationId") or "")[:255] or None
        rec.FromAddress = sender[:255] or None
        rec.Subject = (message.get("subject") or "")[:500] or None
        rec.AttachmentNames = ", ".join(attachment_names)[:1000] or None
        rec.JobID = job_id
        rec.Status = status
        rec.Detail = (detail or "")[:500] or None
        rec.ReceivedAt = (message.get("receivedDateTime") or "")[:30] or None
        _advance_watermark_locked(row, message.get("receivedDateTime"))
        db.session.commit()
    return rec


def _advance_only(row, message: dict) -> None:
    from vim_database.database import db, write_lock

    with write_lock:
        _advance_watermark_locked(row, message.get("receivedDateTime"))
        db.session.commit()


# --------------------------------------------------------------------------
# Sync
# --------------------------------------------------------------------------
def _empty_summary() -> dict:
    return {"checked": 0, "ingested": 0, "skipped": 0, "errors": 0, "jobs": []}


def sync_inbox(app) -> dict:
    """Pull new invoice attachments and start the same extraction jobs as Invoice Upload."""
    summary = _empty_summary()
    if not _ingest_lock.acquire(blocking=False):
        logger.info("[OUTLOOK] Sync already running - skipping overlap")
        summary["detail"] = "A sync is already running."
        return summary
    try:
        with app.app_context():
            return _sync_inbox_locked(app, summary)
    finally:
        _ingest_lock.release()


def _current_watermark(row) -> str:
    from vim_database.database import db, write_lock

    parsed = _parse_iso(row.AfterReceivedAt)
    if parsed is not None:
        return _iso(parsed)
    logger.warning("[OUTLOOK] Watermark %r unreadable - starting from now", row.AfterReceivedAt)
    with write_lock:
        row.AfterReceivedAt = _utc_now_iso()
        db.session.commit()
    return row.AfterReceivedAt


def _list_page(token: str, row, watermark: str, next_link: str | None = None) -> dict:
    if next_link:
        return _graph(token, next_link)
    folder = quote(row.FolderId or "inbox", safe="")
    params = {
        # receivedDateTime must lead the filter and match $orderby (Graph rule).
        "$filter": f"receivedDateTime ge {watermark} and hasAttachments eq true",
        "$orderby": "receivedDateTime asc",
        "$top": str(PAGE_SIZE),
        "$select": "id,internetMessageId,conversationId,from,subject,receivedDateTime",
    }
    return _graph(token, f"/me/mailFolders/{folder}/messages", params)


def _sync_inbox_locked(app, summary: dict) -> dict:
    row = get_account()
    state = connection_state(row)
    if state == STATE_NOT_CONNECTED:
        summary["detail"] = "Outlook is not connected."
        return summary
    if state == STATE_PAUSED:
        summary["detail"] = "Outlook ingest is paused."
        return summary
    if state == STATE_NEEDS_RECONNECT:
        summary["detail"] = "Outlook needs to be reconnected."
        return summary

    _mark_sync()
    try:
        token = _access_token(row)
        senders = sender_set(row)
        page = _list_page(token, row, _current_watermark(row))
        pages = 1
        while True:
            messages = page.get("value") or []
            new_on_page = 0
            for message in messages:
                if not message.get("id"):
                    continue
                summary["checked"] += 1
                if _already_ingested(_message_key(message)):
                    summary["skipped"] += 1
                    _advance_only(row, message)
                    continue
                new_on_page += 1
                _process_message(app, token, row, message, senders, summary)
            # A full page of duplicates (same-second timestamps) would pin the
            # watermark; follow the next page in that case only.
            next_link = page.get("@odata.nextLink")
            if new_on_page or not next_link or not messages or pages >= _MAX_DUPLICATE_PAGES:
                break
            page = _list_page(token, row, "", next_link)
            pages += 1

        _mark_sync()
        return summary
    except OutlookAuthError as e:
        _mark_needs_reconnect(e.reason)
        summary["errors"] += 1
        summary["detail"] = e.reason
        return summary
    except Exception as e:
        detail = friendly_sync_error(e)
        logger.error("[OUTLOOK] Sync failed: %s", detail)
        try:
            _mark_sync(error=detail)
        except Exception:
            logger.exception("[OUTLOOK] Could not store sync error")
        summary["errors"] += 1
        summary["detail"] = detail
        return summary


def _process_message(app, token: str, row, message: dict, senders: set[str], summary: dict) -> None:
    from vim.extraction import jobs
    from vim.extraction import service as extraction_service
    from vim.extraction.due_date import graph_iso_to_ist
    from vim.extraction.receipts import SOURCE_OUTLOOK, record_receipts

    sender = (((message.get("from") or {}).get("emailAddress") or {}).get("address") or "").lower()
    subject = message.get("subject") or ""

    if senders and sender not in senders:
        _record_and_advance(row, message, attachment_names=[], job_id=None,
                            status="skipped", detail="Sender is not in the sender filter.")
        summary["skipped"] += 1
        return

    try:
        attachments, oversized = _download_attachments(token, message["id"])
    except Exception as e:
        if _should_abort_sync(e):
            raise
        logger.error("[OUTLOOK] Attachment download failed for %s: %s", subject, e)
        _record_and_advance(row, message, attachment_names=[], job_id=None,
                            status="error", detail=friendly_sync_error(e))
        summary["errors"] += 1
        return

    too_large = f"Skipped, over 25 MB: {', '.join(oversized)}." if oversized else ""
    if not attachments:
        detail = "No supported invoice attachments." + (f" {too_large}" if too_large else "")
        _record_and_advance(row, message, attachment_names=oversized, job_id=None,
                            status="skipped", detail=detail)
        summary["skipped"] += 1
        return

    staged, names = [], []
    try:
        for filename, data in attachments:
            saved_path, orig_name = extraction_service.stage_bytes(filename, data)
            staged.append((saved_path, orig_name))
            names.append(orig_name)
    except Exception as e:
        logger.error("[OUTLOOK] Could not stage attachments for %s: %s", subject, e)
        _record_and_advance(row, message, attachment_names=names, job_id=None,
                            status="error", detail=friendly_sync_error(e))
        summary["errors"] += 1
        return

    # Before the job starts, so the invoice finds its received date.
    record_receipts(
        [p for p, _ in staged],
        source=SOURCE_OUTLOOK,
        received_at=graph_iso_to_ist(message.get("receivedDateTime")),
    )
    job_id = jobs.create_job(staged)
    jobs.start_job(app, job_id, staged)
    _record_and_advance(row, message, attachment_names=names, job_id=job_id,
                        status="ingested", detail=too_large or None)
    summary["ingested"] += 1
    summary["jobs"].append(job_id)
    logger.info("[OUTLOOK] Ingested '%s' from %s (%d file(s)) job=%s",
                subject or message.get("id"), sender, len(staged), job_id)
