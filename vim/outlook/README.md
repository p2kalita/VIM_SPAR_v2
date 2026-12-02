# Outlook (Microsoft 365) inbox ingest

Reads one Microsoft 365 work mailbox and sends invoice attachments into the
same extraction flow as Gmail ingest and Invoice Upload.

Admin page: **`/admin/outlook`** (sidebar: *Outlook ingest*). Access: the
same admin permission as the other admin pages (`user.manage`).

Access is **read-only**: delegated `Mail.Read` on the signed-in user's own
mailbox. Nothing here sends, moves, flags or deletes mail.

## One-time setup (IT)

1. Entra ID → **App registrations → New registration**
   - Name: `VIM Outlook Ingest`
   - Supported account types: **Accounts in this organizational directory only**
   - Redirect URI: platform **Web**, value
     `http://localhost:5002/admin/outlook/callback`. Use the real host and
     port of the server; the admin page shows the exact value it expects.
2. **API permissions → Add → Microsoft Graph → Delegated**: `Mail.Read`,
   `User.Read`, `offline_access`. If the tenant blocks user consent, click
   **Grant admin consent**.
3. **Certificates & secrets → New client secret**. Copy the *value* and
   **write down the expiry date**. When the secret expires, ingest stops and
   the page shows *Needs reconnect* (see below).
4. Copy the **Application (client) ID** and **Directory (tenant) ID**.

## Settings (`.env`)

| Variable | Required | Meaning |
|---|---|---|
| `OUTLOOK_CLIENT_ID` | yes | Application (client) ID. |
| `OUTLOOK_CLIENT_SECRET` | yes | Client secret value. |
| `OUTLOOK_TENANT_ID` | yes | Directory (tenant) ID. |
| `OUTLOOK_REDIRECT_URI` | no | Override the callback URL (default: this server's `/admin/outlook/callback`). |
| `OUTLOOK_POLL_SECONDS` | no | Default poll interval for a new connection, 30–3600, default 60. The page setting wins once saved. |
| `OUTLOOK_POLLING` | no | `0` / `false` / `off` stops the background poller. *Sync now* still works. |

The three required values are re-read from `.env` on each use. Restart the
server after changing them anyway, so every worker sees the same values.

## Connecting

Click **Connect Outlook** and sign in as the mailbox that receives vendor
invoices. Then choose the **folder** (Inbox by default, or a top-level folder
or a subfolder of Inbox), and optionally a **sender list** (one address per
line, case-insensitive; mail from other senders is recorded as skipped).

## States

| State | Meaning |
|---|---|
| Connected | Checked every *Poll every* seconds. |
| Paused | Nothing is ingested until *Resume*. |
| Needs reconnect | Microsoft rejected the stored sign-in or the app credentials (revoked or expired sign-in, password change, MFA policy, expired client secret). The reason is shown. Polling stops until an admin clicks **Reconnect Outlook**. |
| Not connected | No stored sign-in (never connected, or disconnected). |

Temporary problems (network, throttling, Microsoft outages) only show as
*Last check: …* and are retried on the next check.

## Which mail is ingested

- Only mail received **after** the watermark. Connecting a mailbox for the
  first time, after *Disconnect*, or as a *different* mailbox sets the
  watermark to now. **Reconnecting the same mailbox** after *Needs reconnect*
  keeps it, so mail that arrived in the gap is still ingested.
  *Ignore older mail* sets it to now at any time.
- Oldest first, at most 50 emails per check. The watermark moves past each
  email once it is recorded, so a burst is drained over the next checks.
- Each email is recorded once by its `internetMessageId` (ingested, skipped
  or error) and never ingested again, even if it is moved between folders.
- File attachments with a supported extension only. Images under 20 KB
  (logos, signatures) and files over 25 MB are skipped. Attached emails and
  OneDrive / SharePoint links are ignored.
- An email whose download or staging fails is recorded as *Error* and not
  retried. An auth or temporary error stops the check *before* recording, so
  that email is retried on the next check.
- Each staged file gets a `document_receipt` with source `outlook` and the
  email's received time in IST. The invoice's received date and calculated
  due date come from that.

## Files

```
vim/outlook/
  service.py   settings, MSAL sign-in, token refresh + error classification,
               Graph calls, folder list, sync_inbox()
  poller.py    "outlook-poller" background thread
templates/vim_admin_outlook.html
vim_database/models.py   OutlookAccount, OutlookIngestedMessage
tests/outlook/           isolated tests (fake MSAL + Graph, temporary SQLite)
```

Outcome tracking (which attachments became invoices) is a separate module:
`vim/outlook_tracking/`.

Run the tests:

```
venv\python.exe -m pip install -r requirements-dev.txt
venv\python.exe -m pytest tests/outlook -q
```

## Rollback

Set `OUTLOOK_POLLING=0` to stop all ingest without a deploy. For a full
removal, take out the `app.py` poller hook, the `/admin/outlook*` routes in
`vim/vim_controller.py` and the sidebar item. The two tables become inert.
Invoices already ingested keep `ReceivedSource = 'outlook'`.
