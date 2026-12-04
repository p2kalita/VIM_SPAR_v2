# Outlook to VIM through Power Automate and OneDrive: setup guide

How to get invoices from a Microsoft 365 (Outlook) mailbox into VIM without an
Entra app registration or admin consent. Setup takes about 20 minutes.

```
 Outlook --> Power Automate --> OneDrive --> VIM machine --> VIM
 (email)     (saves the PDF)    (folder)     (synced copy)   (imports it)

 Step 1       Create the OneDrive folder
 Steps 2-6    Build the Power Automate flow
 Step 7       Sync the folder to the machine that runs VIM
 Step 8       Tell VIM where the folder is
 Step 9       Test it from end to end
```

**You need:**
- A Microsoft 365 work account that receives the invoices, with OneDrive and
  Power Automate.
- Access to the machine that runs VIM, and an admin login for VIM.

---

## Step 1: Create the OneDrive folder

1. Open OneDrive in the browser with your **work account**.
2. Create a folder called `VIM-Invoices` at the top level (**My files**).

---

## Step 2: Create the flow

1. Go to **https://make.powerautomate.com** and sign in with the same account.
2. In the left menu, click **+ (Create)**, then **Automated cloud flow**.
3. **Flow name:** `Invoices to VIM`.
4. Under **Choose your flow's trigger**, search for `new email arrives`.
5. Select **When a new email arrives (V3)** with **Office 365 Outlook** under
   it. Don't pick the *Outlook.com* or *Gmail* ones.
6. Click **Create**, not *Skip*.

---

## Step 3: Set up the email trigger

1. Click the **When a new email arrives (V3)** box. Its settings open on the left.
2. Next to **Advanced parameters**, click **Show all**.
3. Set these three, and leave the rest empty:

| Setting | Value |
|---|---|
| **Include Attachments** | `Yes` (otherwise the saved files are empty) |
| **Only with Attachments** | `Yes` |
| **Folder** | `Inbox`, or the folder your invoices go to |

4. Click **<<** to close the panel.

---

## Step 4: Keep only PDF files

1. Click the **+** below the trigger, then **Control → Condition**.
2. Click the left **Choose a value** box, then the **lightning** icon.
3. Search for `attachments name` and select **Attachments Name**. Power Automate
   puts a **For each** box around the condition. That's expected.
4. Change **is equal to** to **ends with**, and type `.pdf` in the right box.
5. In the second row, do the same with `.PDF`.
6. Change **And** to **Or** at the top.

An empty extra row stays at the bottom. Ignore it, it isn't part of the condition.

> **Invoices that arrive as photos or scans:** add rows for `.jpg`, `.jpeg` and
> `.png`. Logos in email signatures are images too, so VIM will then also
> receive some of those.

---

## Step 5: Save the file to OneDrive

1. Click **<<**, then the **+** inside the green **True** box. If you can't see
   it, click the fit-to-screen button at the bottom left.
2. Search for `create file` and select the one under **OneDrive for Business**.
3. If asked, click **Sign in** and use your work account.
4. Fill in the three fields:

| Field | How to fill it |
|---|---|
| **Folder Path** | Click the folder icon, the arrow next to **Root**, then `VIM-Invoices` |
| **File Name** | Click **fx**, paste the expression below, click **Add** |
| **File Content** | Click the lightning icon, search for and select **Attachments Content** |

```
concat(utcNow('yyyyMMdd-HHmmssfff'),'_',item()?['name'])
```

Use this expression exactly. It stops files with the same name from clashing,
and VIM reads the invoice's received date from it. Leave the **False** box empty.

---

## Step 6: Save and test the flow

1. Click **Save** at the top right. This turns the flow on.
2. Send an email with a PDF attached to the mailbox.
3. After a few minutes, the PDF should be in `VIM-Invoices`, named like
   `20261204-071345267_invoice.pdf`. Open it to check that it isn't blank.

Don't continue until this works.

---

## Step 7: Sync the folder to the VIM machine

Do this on the machine that **runs VIM**.

1. Start **OneDrive** from the Start menu and sign in with the same work account.
2. In OneDrive's settings, turn on starting with Windows.
3. In File Explorer, open **OneDrive - \<your company\>** and wait for
   `VIM-Invoices` to appear.
4. Right-click `VIM-Invoices` and choose **Always keep on this device**.

---

## Step 8: Tell VIM where the folder is

1. In File Explorer, right-click `VIM-Invoices` and choose **Copy as path**.
2. Add this line to `.env` in VIM's project folder, with your own path:

```ini
ONEDRIVE_FOLDER='C:\Users\<you>\OneDrive - <your company>\VIM-Invoices'
```

Use **single quotes**. *Copy as path* adds double quotes, so replace them.

| Setting | Required | Meaning |
|---|---|---|
| `ONEDRIVE_FOLDER` | yes | Full path of the synced folder. Empty turns the import off |
| `ONEDRIVE_POLL_SECONDS` | no | Seconds between checks, 30-3600, default 60 |

> **Files already in the folder are imported too.** First remove any that were
> already uploaded to VIM by hand.

3. Restart VIM (`venv\python.exe app.py`).

---

## Step 9: Test it from end to end

1. In VIM, open **OneDrive ingest** in the admin sidebar (`/admin/onedrive`).
   It should show your folder without a warning.
2. Email a new PDF invoice to the mailbox.
3. Wait a few minutes, or click **Check now** once the file is in the folder.
4. The file appears under **Recent files** with its outcome:

| Outcome | Meaning | What to do |
|---|---|---|
| **In progress** | VIM is reading the invoice | Wait, then refresh the page |
| **Processed** | The invoice was saved | Nothing |
| **Pending** | VIM needs a decision, for example the vendor isn't registered | Click **Resolve** |
| **Not invoice** | Empty or unrelated file | Nothing |
| **Dismissed** | Someone stopped it | Nothing |
| **Skipped** | Same content as an earlier file, or over 25 MB | Nothing, or upload it by hand |
| **No invoice** | Extraction failed or was interrupted | Upload the file by hand |

### Resolving a pending document

1. Click **Resolve**, then **Open original file** to check it.
2. Choose what to do:
   - **Vendor not registered or missing:** check the vendor name and click
     **Save invoice & validate**. A new name is registered as a new vendor.
   - **Not an invoice:** click **Process as invoice anyway** if it should be one.
   - **Not needed:** click **Stop**.

---

## If something goes wrong

| What you see | Cause | Fix |
|---|---|---|
| Power Automate mentions a data loss prevention (DLP) policy | IT restricts these connectors | Ask IT to allow Office 365 Outlook with OneDrive for Business |
| No file in OneDrive | The flow is off, or a run failed | Open the flow and check its **28-day run history** |
| Saved files are blank | **Include Attachments** isn't `Yes` | Step 3 |
| Flow runs fail after a password change | The flow's sign-in expired | Open the flow and sign in to its connections again |
| File is in OneDrive online but not on the VIM machine | OneDrive isn't running or signed in there | Step 7 |
| "OneDrive ingest is off" | `ONEDRIVE_FOLDER` is empty | Step 8 |
| "This folder cannot be read" | Wrong path, or the folder hasn't synced | Steps 7-8 |
| File stays under **Waiting** | It's still syncing, locked or empty | Check that OneDrive is running |
| "LLAMA_CLOUD_API_KEY is not set" or "GROQ_API_KEY is not set" | VIM's extraction keys are missing | Add them to `.env`. The files are imported afterwards |
| Every invoice arrives twice | The direct Outlook connection is also on | Use only one. See below |

## Turn it off

- **VIM import:** set `ONEDRIVE_FOLDER=''` in `.env`. Do this before connecting
  Outlook directly (`docs/outlook-setup-guide.md`), or invoices arrive twice.
- **Saving to OneDrive:** open the flow in Power Automate and click **Turn off**.

More detail on how the import works: `vim/onedrive/README.md`.
