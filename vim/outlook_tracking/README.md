# Outlook ingest outcome tracking

Shows what happened to every attachment that Outlook ingest
(`vim/outlook/`) sent to extraction: whether it became an invoice, is
waiting on a decision in Rejected Documents, was not an invoice, or failed.

Admin page: **`/admin/outlook-outcomes`** (sidebar: *Outlook outcomes*).
Access: the same admin permission as the other admin pages (`user.manage`).

## A copy of `gmail_tracking`

This module is a **copy of `vim/gmail_tracking/` as of commit `08b0811`**,
with names changed to Outlook. It was copied, not shared, so the tested Gmail
module stays untouched. A fix in one usually needs to be repeated in the
other. Merging the two into one module with a source column is left for a
later change.

Renamed: tables `outlook_ingested_attachment` / `outlook_ingest_reconcile`
(FK to `outlook_ingested_message`), blueprint `outlook_tracking`, thread
`outlook-tracking`, log tag `[OUTLOOK-TRACKING]`, settings `OUTLOOK_TRACKING*`,
template `vim_admin_outlook_tracking.html`.

**One difference in behaviour (the fallback):** a fallback candidate must have a
`document_receipt` with source **`outlook`**. Files that came through Gmail
or a manual upload are never linked here, even when the file name and time
match. A document with no receipt at all is not linked either.

Known trade-off: Gmail tracking (unchanged) has no such rule. If the same
file name arrives in Gmail and Outlook within the match window, and Gmail's
job is lost, Gmail tracking may still claim the Outlook copy.

## States

| Attachment state | Meaning |
|---|---|
| Processed | An invoice exists in VIM for this file (links to the invoice). |
| Pending | Held in Rejected Documents waiting on a decision, or proceeded with no invoice yet. Links to the held document. |
| Not invoice | Auto-rejected as empty or irrelevant. |
| Dismissed | An admin stopped the held document. |
| Error | Extraction or save failed, or the linked invoice was later deleted. |
| In progress | The extraction job has not finished yet. |

An **email's status** is the first of these that any of its attachments is in:
Error → Pending → In progress → Processed → Dismissed → Not invoice.
**Sent to extraction** means the outcome could not be linked. That covers
emails older than the lookback window, and lost jobs with no unique Outlook
match after 3 attempts. States are worked out each time the page loads.

## How outcomes are linked

1. **From the job (exact).** Every `OUTLOOK_TRACKING_SECONDS` the
   `outlook-tracking` thread reads each ingested email's finished extraction
   job and records each file's stored name, status, failure detail and
   invoice id.
2. **Fallback (best effort).** If the job is gone (jobs live in memory for an
   hour and are lost on restart), the attachment's file name is matched
   against `invoice_document` / `rejected_document` created between 2 minutes
   before and `OUTLOOK_TRACKING_MATCH_HOURS` after the email was ingested,
   **restricted to files received from Outlook**. A link is made only when
   there is exactly one such match not already claimed by another Outlook
   email.

## Settings (`.env`, all optional)

| Variable | Default | Meaning |
|---|---|---|
| `OUTLOOK_TRACKING` | `1` | `0` / `false` / `off` / `no` stops the background reconciler. The page still shows what is already linked. Independent of `OUTLOOK_POLLING`. |
| `OUTLOOK_TRACKING_SECONDS` | `30` | Reconciler interval, clamped to 10–600. |
| `OUTLOOK_TRACKING_LOOKBACK_DAYS` | `7` | How far back emails are reconciled (1–365). Older unlinked emails show *Sent to extraction*. |
| `OUTLOOK_TRACKING_MATCH_HOURS` | `2` | Fallback match window after ingest (1–72). |

## Files

```
vim/outlook_tracking/
  __init__.py     init_outlook_tracking(app): tables, blueprint, reconciler,
                  and the outlook_tracking_enabled flag the sidebar checks
  models.py       outlook_ingested_attachment, outlook_ingest_reconcile
  settings.py     the environment variables above
  reconciler.py   background linking (job capture + Outlook-only fallback)
  outcomes.py     state derivation, rollup, dashboard query
  routes.py       /admin/outlook-outcomes
templates/vim_admin_outlook_tracking.html
tests/outlook_tracking/   isolated tests (temporary SQLite, never the real DB)
```

Run the tests:

```
venv\python.exe -m pytest tests/outlook_tracking -q
```

## Wiring and rollback

`app.py` calls `init_outlook_tracking(app)` right after
`init_gmail_tracking(app)`, before `db.create_all()`. The *Outlook outcomes*
sidebar item in `templates/admin_base.html` only shows when that call has
run. To roll back, remove the call (and optionally the sidebar block). The two
tables become inert.
