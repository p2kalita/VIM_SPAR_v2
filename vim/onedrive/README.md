# OneDrive folder ingest

Imports invoice files from a OneDrive-synced folder into the normal extraction
flow. It needs no Microsoft app registration or admin consent in VIM: a Power
Automate flow puts the files in OneDrive, OneDrive syncs them to this machine,
and VIM reads the local folder.

    Outlook --> Power Automate --> OneDrive --> this machine --> VIM

## Setup

1. **Power Automate flow** (runs as the mailbox owner):
   - Trigger: *When a new email arrives (V3)*, Office 365 Outlook. Include
     Attachments = Yes, Only with Attachments = Yes, Folder = Inbox.
   - For each attachment whose name ends with `.pdf` or `.PDF`: OneDrive for
     Business *Create file* in `/VIM-Invoices`.
     - File Name: `concat(utcNow('yyyyMMdd-HHmmssfff'),'_',item()?['name'])`
     - File Content: *Attachments Content*
2. **OneDrive** on the machine that runs VIM: signed in, set to start with
   Windows, and the folder set to **Always keep on this device**.
3. **`.env`**: set the folder. VIM picks it up at the next check.

| Setting | Default | Meaning |
|---|---|---|
| `ONEDRIVE_FOLDER` | empty (off) | Full path of the synced folder, in single quotes |
| `ONEDRIVE_POLL_SECONDS` | 60 | Seconds between checks, 30-3600 |

Files already in the folder are imported too. Remove any that were uploaded by
hand before turning this on.

## How it works

- Only supported file types directly in the folder are imported, at most 20 per
  check. VIM never changes the folder.
- A file is imported once. A copy with the same content under a new name is
  skipped. Files over 25 MB are skipped.
- Files that are empty, locked or still syncing wait for the next check.
- The received date comes from the time stamp in the file name (UTC, converted
  to IST). Files without one get the import date.

The **OneDrive ingest** admin page shows each file's outcome:

- **Pending**: held for a decision. Click **Resolve** to confirm the vendor, or
  to process the document as an invoice anyway. VIM then saves the invoice and
  validates it. **Stop** closes it without an invoice.
- **No invoice**: extraction failed or VIM restarted during it. Upload that
  file by hand.

## Avoid double imports

If the direct Outlook connection is set up later, empty `ONEDRIVE_FOLDER` first.
Otherwise every invoice arrives twice.

## Turn it off

Set `ONEDRIVE_FOLDER=''`. Keep the line: removing it only takes effect after a restart.
