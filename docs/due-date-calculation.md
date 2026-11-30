# How due dates are calculated

Every invoice carries two due dates:

| Field | What it is | Who sets it |
|---|---|---|
| **Printed due date** (`Invoice.DueDate`) | The due date exactly as printed on the invoice | The vendor. Read by extraction and never changed by the calculation |
| **Calculated due date** (`Invoice.CalculatedDueDate`) | The date AP works to | This system |

```
Calculated Due Date = Received Date + Term Days
```

The dashboard's urgency is driven by the **calculated** date: the Overdue tile, the Overdue filter, "due in 7 days" and the **Due dates** window. The printed date is shown underneath it in grey.

The rules live in `vim/extraction/due_date.py`. The behaviour contract, with every scenario, is in `openspec/specs/invoice-due-date/spec.md`.

---

## 1. Received Date: when the invoice reached us

The received date is a calendar date in **Indian Standard Time (IST, UTC+05:30)**. It is recorded the moment the file is saved, before extraction starts, in the `document_receipt` table.

| How the invoice arrived | Received Date | Source shown |
|---|---|---|
| Attachment on an email pulled from Gmail | The day the email **arrived in the Gmail mailbox** (Gmail's `internalDate`), converted to IST | `gmail` |
| Uploaded by hand on the Invoice Upload page | The day of the upload | `upload` |
| Gmail email with no arrival time | The day it was pulled from Gmail | `gmail` |
| No receipt record found (any other path) | The day the invoice row is created | `upload` |

### Received-date scenarios

| Scenario | Result |
|---|---|
| Email arrives 01-Dec-2026 10:15 IST | Received 01-Dec-2026 |
| Email arrives 30-Nov-2026 20:00 **UTC** (= 01-Dec 01:30 IST) | Received **01-Dec-2026**, not 30-Nov |
| One email carries three invoice attachments | All three get the same received date |
| Invoice held for vendor approval on 01-Dec, approved on 05-Dec | Received stays **01-Dec** (the email date), not the approval date |
| Not-an-invoice hold, admin chooses "proceed" days later | Received stays the original email or upload date |
| Same document re-extracted a week later | Received date **does not change** |

Once set, the received date is never overwritten.

---

## 2. Term Days: how long the vendor gives us

The system tries four sources **in this order** and uses the first one that works. The one it used is stored in `Invoice.PaymentTermSource`.

```
 1. Printed dates   due date - invoice date (both printed on the invoice)   -> "dates"
 2. Printed terms   payment-terms text, e.g. "Net 30"                      -> "invoice"
 3. Vendor master   the vendor's Payment term (days)                       -> "vendor"
 4. Default         30 days                                                -> "default"
```

### Source 1: printed dates (wins whenever usable)

```
Term Days = Printed Due Date - Printed Invoice Date
```

The vendor gives N days from the date on the invoice. The system restarts those same N days on the day the invoice actually reached you.

The printed dates count as **usable** only when all of these hold:

| Check | If it fails |
|---|---|
| Both an invoice date and a due date were printed. A missing date is stored as `1970-01-01`, and anything before `2000-01-01` counts as not printed | Fall through to source 2 |
| The due date is not before the invoice date | Fall through (treated as a misread) |
| The gap is 365 days or less | Fall through (probably a misread year) |

A due date equal to the invoice date gives **0 days**, so the invoice is due on the day it was received.

### Source 2: printed payment terms text

Used only when the printed dates are not usable. Matching ignores case and extra spaces, and a trailing full stop is allowed.

| Printed text | Term days |
|---|---|
| `Net 30`, `NET30`, `net 30 days` | 30 |
| `30 days`, `30 day` | 30 |
| `N30` | 30 |
| `2/10 Net 30`, `2/10, net 45` (early-payment discount) | 30 / 45 (the net figure; the discount is ignored) |
| `Due on receipt`, `Due upon receipt`, `Immediate`, `Immediately` | 0 |
| `Net 0` | 0 |
| `Net 30 EOM`, `30 days end of month` | **Not read** (end-of-month terms are not supported) |
| `Net 999` (over 365) | **Not read** |
| `As per agreement`, `Payment within 30 days of delivery`, `if paid on or before: April 04, 2026`, anything else | **Not read** |

"Not read" means the system falls through to source 3.

### Source 3: vendor master

The **Payment term (days)** field on *Vendors → Edit vendor*.

| Situation | Value |
|---|---|
| New vendor (created by hand or automatically from an invoice) | 30 |
| Existing vendors when this feature was installed | Set to 30 once, on the first start |
| Admin enters 0–365 (whole number) | Saved |
| Admin enters `-5`, `366`, `12.5`, `abc` | Rejected with an error; nothing on the form is saved |
| Admin clears the field | Stored as empty, so these invoices use source 4 (30 days) |

A vendor term of **0** is a real term (due on receipt), not "empty".

### Source 4: default

**30 days**, used only when sources 1–3 all fail.

---

## 3. Worked examples, one per path

All examples use received date **20-Nov-2026** unless stated.

| # | Printed invoice date | Printed due date | Printed terms | Vendor term | Source used | Term days | **Calculated due** |
|---|---|---|---|---|---|---|---|
| A | 01-Nov-2026 | 01-Dec-2026 | (none) | 60 | dates | 30 | **20-Dec-2026** |
| B | 01-Nov-2026 | 15-Dec-2026 | Net 30 | 60 | dates (beats "Net 30") | 44 | **03-Jan-2027** |
| C | 01-Nov-2026 | 01-Nov-2026 | (none) | 60 | dates | 0 | **20-Nov-2026** |
| D | 01-Nov-2026 | (none) | Net 45 | 60 | invoice | 45 | **04-Jan-2027** |
| E | 01-Nov-2026 | 01-Oct-2026 (before invoice date) | Net 45 | 60 | invoice | 45 | **04-Jan-2027** |
| F | 01-Nov-2026 | 01-Dec-2027 (gap > 365) | (none) | 60 | vendor | 60 | **19-Jan-2027** |
| G | (none) | 01-Dec-2026 | (none) | 60 | vendor | 60 | **19-Jan-2027** |
| H | 01-Nov-2026 | (none) | As per agreement | 60 | vendor | 60 | **19-Jan-2027** |
| I | 01-Nov-2026 | (none) | Net 30 EOM | 45 | vendor | 45 | **04-Jan-2027** |
| J | 01-Nov-2026 | (none) | Due on receipt | 60 | invoice | 0 | **20-Nov-2026** |
| K | 01-Nov-2026 | (none) | (none) | 0 | vendor | 0 | **20-Nov-2026** |
| L | 01-Nov-2026 | (none) | (none) | (empty) | default | 30 | **20-Dec-2026** |
| M | invoice with **no received date** (see §5) | | | | (still resolved) | | **none** (dashboard uses the printed date) |

---

## 4. When the calculated date is recalculated

| Event | Recalculated? | Notes |
|---|---|---|
| Invoice first saved | Yes | Received date set, then terms resolved |
| Same document re-extracted | Yes | Terms and dates are re-read from the new extraction; **received date kept** |
| Admin edits the invoice's **payment terms** (validation edit) | Yes | e.g. received 01-Dec, terms set to "Net 15" gives 16-Dec, if the printed dates aren't usable |
| Admin edits the invoice's **printed due date** (validation edit) | Yes | e.g. invoice date 01-Nov, received 20-Nov, due edited to 21-Nov gives 20 days from dates, so 10-Dec |
| Admin edits both in one save | Yes, once, using both new values | |
| Admin changes a **vendor's** payment term | **No**, for invoices already saved | Only invoices loaded afterwards use the new term |
| Server start | Only for invoices with a received date, **usable printed dates** and a source other than `dates` | Brings forward invoices saved before printed dates became the first source. Running it again changes nothing |

---

## 5. Invoices that existed before this feature (backfill)

On the first start after installation, each invoice with no received date is filled in once:

| What is available | Received Date | Source |
|---|---|---|
| A linked Gmail email (via Ingest outcomes tracking) | Earliest arrival time of that email, in IST | `gmail` |
| No Gmail link, but a stored document | Earliest document upload date | `upload` |
| Neither | Left empty, so there is **no calculated due date** | — |

Term days and the calculated date are then worked out with the order in §2. Running the backfill again changes nothing.

---

## 6. How the dashboard uses the dates

### Which date decides urgency (the "effective" due date)

```
effective due = calculated due date
                else the printed due date (if one was printed)
                else none, and the invoice is left out of all due-date counts
```

| Place | Rule |
|---|---|
| **Overdue** tile and **Overdue** filter | Open invoices (anything not *Rejected*) with effective due **before today** |
| "N due in 7 days" | Effective due from **today to today + 7** |
| **Due dates** window | Every open invoice with an effective due date, **earliest first**, no row limit |
| "Missing due date" count | Still based on the **printed** due date |

**Today** is the current date in IST.

### Row status in the Due dates window

| Effective due vs today | Shown as | Colour |
|---|---|---|
| Before today | `N days overdue` | red |
| Today | `Due today` | amber |
| After today | `in N days` | green |

### Heading of the Due dates window

```
3 overdue . 4,200.00 open value . 2 due in 7 days . 9 later
Overdue  [1-30 days 2] [31-60 days 1] [61-90 days 0] [90+ days 0]
```

- *due in 7 days* covers today through day 7. *later* is day 8 onward.
- The age bands count overdue invoices only: 1–30, 31–60, 61–90 and 91+ days overdue.

### The grey line and the mismatch flag

| Situation | Grey line | Flag |
|---|---|---|
| Calculated = printed | `printed 30-Dec-2026` | none |
| Source `dates`, received **after** the invoice date | `printed 13-Apr-2026` | `! received 261 days after invoice date` |
| Source `dates`, received **before** the invoice date | `printed …` | `! received 1 day before invoice date` |
| Any other source, calculated later than printed | `printed 05-Dec-2026` | `! 7 days later than printed` |
| Any other source, calculated earlier than printed | `printed …` | `! 1 day earlier than printed` |
| No printed due date | `not on invoice` | none |
| No calculated date (falls back to printed) | `Due 01-Dec-2026 (printed)` | none |

With source `dates`, *calculated minus printed* always equals *received minus invoice date*. That is why the flag shows how long the invoice took to reach you, rather than "later than printed".

### Source label next to the date

| Source | Label |
|---|---|
| dates | `invoice dates · 30d` |
| invoice | `invoice terms · Net 30` (the printed text) |
| vendor | `vendor terms · 45d` |
| default | `default · 30d` |

---

## 7. What is not supported

- End-of-month terms (`EOM`, "end of month") and business-day or holiday calendars. These fall through to the vendor term.
- Editing the **invoice date** through the validation edit screen. A changed invoice date only takes effect on re-extraction.
- The approver, vendor and events screens still show the printed due date only.

---

## Where it lives

| Concern | File |
|---|---|
| Rules (parsing, order, arithmetic, IST conversion) | `vim/extraction/due_date.py` |
| Receipt recording | `vim/extraction/receipts.py`, called from `vim/gmail/service.py` and the upload route in `vim/vim_controller.py` |
| Applied on save | `vim/extraction/load.py` (`_set_received_and_due`) |
| Recalculated on edit | `vim/vim_controller.py` (`api_validation_edit_invoice`) |
| Vendor term field | `vim/vim_controller.py` (`admin_edit_vendor`), `templates/vim_admin_vendor_edit.html` |
| Backfill and startup recompute | `vim_database/migrate.py` (`run_startup_migrations`) |
| Dashboard | `vim/dashboard/service.py`, `templates/vim_admin_kpi_dashboard.html` |
| Tests (one per scenario) | `tests/due_date/` |
