"""Fakes for MSAL and Microsoft Graph used by the Outlook tests. No network."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone


# --------------------------------------------------------------------------
# MSAL
# --------------------------------------------------------------------------
class FakeCache:
    def __init__(self, serialized=None):
        self.data = json.loads(serialized) if serialized else {}
        self.has_state_changed = False

    def deserialize(self, text):
        self.data = json.loads(text)

    def serialize(self):
        return json.dumps(self.data)


class FakeMsalApp:
    """Configurable stand-in for msal.ConfidentialClientApplication."""

    silent_result: dict | None = {"access_token": "tok"}
    silent_raises: Exception | None = None
    code_result: dict = {"access_token": "tok", "id_token_claims": {"preferred_username": "ap@company.test"}}
    refreshed = False

    def __init__(self, cache=None):
        self.cache = cache

    def initiate_auth_code_flow(self, **kwargs):
        return {"auth_uri": "https://login.microsoftonline.com/fake/authorize",
                "state": "st-1", "kwargs": kwargs}

    def acquire_token_by_auth_code_flow(self, flow, response):
        if response.get("state") != flow.get("state"):
            raise ValueError("state mismatch")
        result = dict(type(self).code_result)
        if "error" not in result and self.cache is not None:
            self.cache.data = {"account": result.get("id_token_claims", {}).get("preferred_username")}
        return result

    def get_accounts(self):
        account = (self.cache.data or {}).get("account") if self.cache else None
        return [{"username": account}] if account else []

    def acquire_token_silent_with_error(self, scopes, account=None):
        if type(self).silent_raises:
            raise type(self).silent_raises
        if type(self).refreshed and self.cache is not None:
            self.cache.data["refreshed"] = True
            self.cache.has_state_changed = True
        return type(self).silent_result


def install_msal(monkeypatch, **attrs):
    """Patch vim.outlook.service to use FakeMsalApp / FakeCache; returns the class."""
    from vim.outlook import service

    cls = type("FakeMsal", (FakeMsalApp,), dict(attrs))
    monkeypatch.setattr(service, "_msal_app", lambda cache=None: cls(cache))
    monkeypatch.setattr(service, "_new_cache", lambda serialized=None: FakeCache(serialized))
    return cls


def token_json(email="ap@company.test") -> str:
    return json.dumps({"account": email})


# --------------------------------------------------------------------------
# Graph
# --------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status=200, body=None, content=b"", headers=None):
        self.status_code = status
        self._body = body
        self.content = content
        self.headers = headers or {}
        self.text = json.dumps(body) if body is not None else ""

    def json(self):
        return self._body


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGraph:
    """In-memory mailbox served through service._http_get.

    messages: list of dicts with id, internetMessageId, receivedDateTime,
    from, subject, folder and 'attachments' (list of attachment dicts with
    'id', 'name', '@odata.type', 'size', 'data').
    """

    def __init__(self):
        self.messages: list[dict] = []
        self.folders = [{"id": "inbox-id", "displayName": "Inbox"},
                        {"id": "archive-id", "displayName": "Archive"}]
        self.inbox_children = [{"id": "vendor-id", "displayName": "Vendor Invoices"}]
        self.calls: list[str] = []
        self.fail: dict[str, FakeResponse] = {}     # url substring -> response
        self.me = {"mail": "ap@company.test", "userPrincipalName": "ap@company.test"}
        self._seq = 0

    # ---- builders ----
    def add(self, *, received: datetime, subject="Invoice", sender="billing@vendor.test",
            attachments=None, folder="inbox", internet_id=None):
        self._seq += 1
        mid = f"m{self._seq}"
        msg = {
            "id": mid,
            "internetMessageId": internet_id if internet_id is not None else f"<{mid}@vendor.test>",
            "conversationId": f"c{self._seq}",
            "receivedDateTime": iso(received),
            "from": {"emailAddress": {"address": sender}},
            "subject": subject,
            "folder": folder,
            "attachments": attachments if attachments is not None else [pdf("invoice.pdf")],
        }
        self.messages.append(msg)
        return msg

    # ---- transport ----
    def get(self, url, *, headers, params):
        self.calls.append(url)
        for marker, resp in self.fail.items():
            if marker in url:
                return resp
        path = url.split("graph.microsoft.com/v1.0", 1)[-1]
        if path.startswith("/me/mailFolders/inbox/childFolders"):
            return FakeResponse(body={"value": self.inbox_children})
        if path == "/me/mailFolders":
            return FakeResponse(body={"value": self.folders})
        if path == "/me":
            return FakeResponse(body=self.me)
        if path.startswith("/me/mailFolders/") and path.endswith("/messages"):
            folder = path.split("/")[3]
            return self._list(folder, params)
        if path.startswith("/next/"):
            folder, offset, watermark = path.split("/")[2:5]
            return self._list(folder, {"$filter": f"receivedDateTime ge {watermark} and x",
                                       "$top": "50"}, offset=int(offset))
        if path.startswith("/me/messages/"):
            parts = path.split("/")
            msg = next(m for m in self.messages if m["id"] == parts[3])
            if len(parts) == 5:
                return FakeResponse(body={"value": [
                    {k: v for k, v in a.items() if k != "data"} for a in msg["attachments"]
                ]})
            att = next(a for a in msg["attachments"] if a["id"] == parts[5])
            return FakeResponse(content=att.get("data", b""))
        return FakeResponse(status=404, body={"error": {"code": "NotFound", "message": path}})

    def _list(self, folder, params, offset=0):
        folder_key = {"inbox": "inbox", "inbox-id": "inbox"}.get(folder, folder)
        watermark = params["$filter"].split("ge ", 1)[1].split(" ", 1)[0]
        top = int(params.get("$top") or 50)
        rows = sorted(
            (m for m in self.messages
             if m["folder"] == folder_key and m["receivedDateTime"] >= watermark and m["attachments"]),
            key=lambda m: m["receivedDateTime"],
        )
        page = rows[offset:offset + top]
        body = {"value": [{k: v for k, v in m.items() if k not in ("attachments", "folder")}
                          for m in page]}
        if offset + top < len(rows):
            body["@odata.nextLink"] = (
                f"https://graph.microsoft.com/v1.0/next/{folder}/{offset + top}/{watermark}"
            )
        return FakeResponse(body=body)


_att_seq = iter(range(1, 10**6))


def pdf(name="invoice.pdf", size=2048):
    data = b"%PDF-1.4 " + b"x" * size
    return {"id": f"a{next(_att_seq)}", "name": name, "@odata.type": "#microsoft.graph.fileAttachment",
            "size": len(data), "contentType": "application/pdf", "isInline": False, "data": data}


def image(name="scan.png", size=40 * 1024):
    data = b"\x89PNG" + b"x" * size
    return {"id": f"a{next(_att_seq)}", "name": name, "@odata.type": "#microsoft.graph.fileAttachment",
            "size": len(data), "contentType": "image/png", "isInline": False, "data": data}


def other(kind: str, name: str):
    return {"id": f"a{next(_att_seq)}", "name": name, "@odata.type": f"#microsoft.graph.{kind}",
            "size": 100, "contentType": "", "isInline": False}


def big_pdf(name="big.pdf", size=40 * 1024 * 1024):
    # Graph reports the size; the body is never downloaded.
    return {"id": f"a{next(_att_seq)}", "name": name, "@odata.type": "#microsoft.graph.fileAttachment",
            "size": size, "contentType": "application/pdf", "isInline": False, "data": b""}


def connect_account(*, email="ap@company.test", watermark: datetime | None = None,
                    folder_id=None, senders=None, enabled=True, needs_reconnect=False):
    """Insert a connected OutlookAccount row. Call inside an app context."""
    from vim_database.database import db
    from vim_database.models import OutlookAccount

    watermark = watermark or (datetime.now(timezone.utc) - timedelta(days=1))
    row = OutlookAccount(
        Email=email, TokenJson=token_json(email), Enabled=enabled,
        NeedsReconnect=needs_reconnect, FolderId=folder_id, SenderFilter=senders,
        PollSeconds=60, AfterReceivedAt=iso(watermark),
    )
    db.session.add(row)
    db.session.commit()
    return row
