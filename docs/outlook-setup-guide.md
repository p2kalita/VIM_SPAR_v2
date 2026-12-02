# Outlook (Microsoft 365) ingest: setup guide

How to get every `.env` value VIM needs to read invoices from a Microsoft 365
mailbox, and how to connect it.

All required values come from **one app registration** in Microsoft Entra.
Registering an app and granting consent usually needs an IT admin. If your
account can't do these steps, send this guide to IT.

The values go in **`D:\SPAR-NSR\VIM_SPAR_v2\.env`** (the project root).

```
 Entra admin center
   |
   +-- 1. Register app ------------> OUTLOOK_CLIENT_ID, OUTLOOK_TENANT_ID
   +-- 2. Add redirect URI --------> OUTLOOK_REDIRECT_URI
   +-- 3. Add Mail.Read permission
   +-- 4. Grant admin consent (if needed)
   +-- 5. Create client secret ----> OUTLOOK_CLIENT_SECRET
```

---

## Step 1: Register the app

1. Go to **https://entra.microsoft.com** and sign in with your work account.
2. In the left menu, open **Identity → Applications → App registrations**.
3. Click **+ New registration** and fill in:
   - **Name:** `VIM Outlook Ingest`
   - **Supported account types:** *Accounts in this organizational directory only (Single tenant)*
   - **Redirect URI:** choose platform **Web** and enter:
     ```
     http://localhost:5002/admin/outlook/callback
     ```
4. Click **Register**.
5. On the app's **Overview** page, copy these two values:

| Shown in Entra as | Goes in `.env` as |
|---|---|
| Application (client) ID | `OUTLOOK_CLIENT_ID` |
| Directory (tenant) ID | `OUTLOOK_TENANT_ID` |

---

## Step 2: Check the redirect URI

1. Open **Authentication** in the app's menu.
2. Under **Web → Redirect URIs**, make sure
   `http://localhost:5002/admin/outlook/callback` is listed.
3. If VIM will run on another machine or port, add that address too, for
   example `http://<server-name>:5002/admin/outlook/callback`. Entra accepts
   plain `http` only for `localhost`, so any other host needs `https`.
4. Click **Save**.

> **Open VIM with the same host name you registered.** If the redirect URI
> says `localhost`, open VIM at `http://localhost:5002`, not
> `http://127.0.0.1:5002`. Your browser treats the two as different sites, so
> VIM loses track of the sign-in when Microsoft sends you back, and you'd see
> "Sign-in session expired". Setting `OUTLOOK_REDIRECT_URI` in `.env` to
> exactly what you registered also helps.

---

## Step 3: Add the mail permission

1. Open **API permissions**. `User.Read` is already listed; keep it.
2. Click **+ Add a permission → Microsoft Graph → Delegated permissions**.
3. Search for and tick **`Mail.Read`** and **`offline_access`**.
4. Click **Add permissions**.

The list should now show three Microsoft Graph permissions, all of type
*Delegated*:

| Permission | Why VIM needs it |
|---|---|
| `Mail.Read` | Read mail and attachments (read-only) |
| `User.Read` | Show which mailbox is connected |
| `offline_access` | Keep working without signing in again every hour |

**Don't add** `Mail.ReadWrite`, `Mail.Send`, or any *Application* permission.
VIM doesn't need them.

---

## Step 4: Grant admin consent (if your company requires it)

Still on **API permissions**, look at the **Status** column:

- **"Granted for <your company>"** (green tick): nothing to do.
- **"Not granted"**, or a **Grant admin consent** button you can't click: an
  admin has to click **Grant admin consent for <company> → Yes**. That takes a
  Global Administrator, Cloud Application Administrator or Application
  Administrator.

If this is skipped and your company blocks users from approving apps,
Microsoft shows **"Need admin approval"** when you click Connect Outlook, and
VIM reports "Admin consent is required".

### What the admin does (about 1 minute)

1. Sign in at **https://entra.microsoft.com** with an admin account.
2. Go to **Identity → Applications → App registrations → All applications →
   VIM Outlook Ingest**.
3. Open **API permissions** and click **Grant admin consent for <company> → Yes**.
4. Check that all three permissions show a green tick: **Granted for <company>**.

The portal button is the simplest way. There's also a direct consent link,
but after approving it would send the admin back to VIM, which would show a
confusing "Sign-in session expired" message. Ignore that if the admin goes
that route.

The consent is needed even when VIM only reads **your own** mailbox. The
block comes from a company-wide setting, not from whose mail it is. It's a
one-time approval for the app.

### Message you can send to IT

> **Subject:** Admin consent needed for "VIM Outlook Ingest" app registration
>
> Hi, I've registered an app in our Entra tenant called **VIM Outlook Ingest**
> (Application ID: `<paste your OUTLOOK_CLIENT_ID>`). It lets our VIM invoice
> system read vendor invoices arriving in my mailbox.
>
> Could you please grant admin consent? Entra → App registrations → All
> applications → VIM Outlook Ingest → API permissions → **Grant admin consent**.
>
> Permissions requested, all **delegated** (it can only read the mailbox of the
> user who signs in):
> - `Mail.Read`: read mail and attachments (read-only; it cannot send, move or delete mail)
> - `User.Read`: read the signed-in user's email address
> - `offline_access`: stay signed in between checks
>
> No application-level permissions, and no access to other users' mailboxes. Thanks!

Paste your real client ID where it says `<paste your OUTLOOK_CLIENT_ID>`.
**Don't include the client secret.**

---

## Step 5: Create the client secret

1. Open **Certificates & secrets → Client secrets → + New client secret**.
2. **Description:** `VIM`. **Expires:** choose a period, at most 24 months.
   Pick the longest your company allows.
3. Click **Add**.
4. **Copy the Value column right away.** Entra shows it only once, and once
   you leave the page you'll have to create a new secret.

| Shown in Entra as | Goes in `.env` as |
|---|---|
| **Value** (long string, often contains `~`) | `OUTLOOK_CLIENT_SECRET` |
| ~~Secret ID~~ (looks like a GUID) | Not used. It's a common mistake to copy this one. |

5. **Write down the expiry date** and set a reminder a couple of weeks before
   it. When the secret expires, the VIM page shows "Needs reconnect", saying
   the client secret is invalid or expired. To fix it, repeat this step, paste
   the new value into `.env`, restart, and reconnect.

---

## Step 6: Fill in `.env`

Add these lines to `D:\SPAR-NSR\VIM_SPAR_v2\.env`:

```ini
# --- Outlook (Microsoft 365) ingest ---
OUTLOOK_CLIENT_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
OUTLOOK_TENANT_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
OUTLOOK_CLIENT_SECRET=paste-the-Value-here
OUTLOOK_REDIRECT_URI=http://localhost:5002/admin/outlook/callback

# Optional (these are the defaults)
# OUTLOOK_POLL_SECONDS=60
# OUTLOOK_POLLING=1
# OUTLOOK_TRACKING=1
```

- No quotes and no spaces around `=`.
- `.env` now holds a password. Don't commit it or paste it into chat or tickets.

### All Outlook settings

| Variable | Required | Meaning |
|---|---|---|
| `OUTLOOK_CLIENT_ID` | yes | Application (client) ID from Step 1 |
| `OUTLOOK_TENANT_ID` | yes | Directory (tenant) ID from Step 1 |
| `OUTLOOK_CLIENT_SECRET` | yes | Secret **Value** from Step 5 |
| `OUTLOOK_REDIRECT_URI` | no | Callback URL; must match Step 2 exactly. Defaults to this server's `/admin/outlook/callback` |
| `OUTLOOK_POLL_SECONDS` | no | Default check interval for a new connection, 30–3600, default 60 |
| `OUTLOOK_POLLING` | no | `0` / `false` / `off` stops the background checks (*Sync now* still works) |
| `OUTLOOK_TRACKING` | no | `0` / `false` / `off` / `no` stops the outcome tracking on *Outlook outcomes* |
| `OUTLOOK_TRACKING_SECONDS` | no | Tracking interval, 10–600, default 30 |
| `OUTLOOK_TRACKING_LOOKBACK_DAYS` | no | How far back outcomes are tracked, 1–365, default 7 |
| `OUTLOOK_TRACKING_MATCH_HOURS` | no | Fallback match window, 1–72, default 2 |

---

## Step 7: Connect

1. Restart VIM (`venv\python.exe app.py`).
2. Open **http://localhost:5002/admin/outlook**. The yellow "Add OUTLOOK_… to
   .env" box should be gone.
3. Click **Connect Outlook** and sign in as the mailbox that receives vendor
   invoices. You may see a short consent screen once; accept it.
4. You should come back to a green **Connected** badge showing your mailbox.
5. Pick the folder, click **Save settings**, and send a test PDF invoice to
   that mailbox.
6. It should appear under *Recent mailbox items* as **Sent to extraction**,
   and later as **Processed** on **Outlook outcomes**
   (`/admin/outlook-outcomes`).

VIM only sees mail that arrives in the mailbox **after** you connect. Vendors
need to send invoices to this address, or you can forward them here.

---

## If something goes wrong

| What you see | Cause | Fix |
|---|---|---|
| Microsoft: "Need admin approval" | Your company blocks user consent | Step 4: ask IT to grant admin consent |
| "Add OUTLOOK_… to .env" | A value is missing or misspelled | Check the names in `.env`, then restart |
| "Redirect URI mismatch" | The address you used isn't registered | Step 2: add the exact URL and open VIM with that same host |
| "Admin consent is required" | Consent wasn't granted | Step 4 |
| "Client secret is invalid or expired" | You copied the Secret ID instead of the Value, or the secret expired | Step 5 |
| "OUTLOOK_CLIENT_ID was not found in this tenant" | The client ID and tenant ID come from different places | Copy both again from the same app's Overview page |
| "Sign-in session expired" | You started on `127.0.0.1` but came back on `localhost`, or the other way round | Always use the same host |
| "Microsoft refused access (403)" | `Mail.Read` is missing or not consented | Steps 3–4 |
| "Needs reconnect" | Sign-in expired or was revoked, or the secret expired | Click **Reconnect Outlook**; if the reason mentions the secret, do Step 5 first |

More detail on how ingest works: `vim/outlook/README.md` and
`vim/outlook_tracking/README.md`.
