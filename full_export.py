"""
AI-BOS — Export everything: the owner's whole record in one ZIP (2 Jan 2027).

The privacy page, the pricing page and the trust page all say an owner can take
their full history away at any time, on any plan. What they could take was two
files: the live entries and the monthly profit. Everything else they had typed
in (customers' numbers, invoices, staff, payslips, bookings, guests, stock, the
files they uploaded, their chats) had no way out. This is the way out.

WHAT IS IN IT
  READ ME FIRST.txt     what is here, how much of it, and what is not and why
  Your records.xlsx     a sheet for each kind of record, every line with its date
  Invoices/             each invoice as a PDF
  Payslips/2026-07/     each payslip as a PDF
  Uploaded files/       the files they gave AI-BOS, as they gave them

RULES
  • The owner only. It holds what everyone earns and guests' ID numbers, which
    staff and the accountant may not open anywhere else either.
  • Every business the owner has, with a Business column. "Everything" cannot
    mean "the one that happens to be open".
  • Never short without saying so. A table that cannot be read fails the
    export, rather than handing over a file that looks whole. A single file or
    PDF that cannot be added is named in READ ME FIRST.txt and on the screen.
  • No secrets. Payment keys and the links that let anyone holding them act as
    the business stay behind (exports._SECRET).
  • New columns look after themselves: whatever a sheet has no column for goes
    in its "Other details" (exports.leftovers).

WHY A JOB AND NOT ONE REQUEST
  The website passes every call through a function that is stopped after 60
  seconds, and the API runs on a small shared machine. So the ZIP is built in
  the background into a file on disk, the screen asks how it is going, and the
  finished file is fetched in one quick read. One is built at a time, a page of
  records in memory at a time. The file is deleted half an hour later.

Offline-tested in test_full_export.py.
"""

import glob
import io
import logging
import os
import re
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone

import digital_twin as twin
import exports
from exports import as_day, in_words, leftovers

log = logging.getLogger("aibos.full_export")

PAGE = 1000
KEEP_SECONDS = 30 * 60
# The finished file has to come back through the website in under a minute, so
# uploads stop being added past this and READ ME FIRST.txt names the rest.
MAX_UPLOAD_BYTES = 150 * 1024 * 1024
_PREFIX = "aibos-export-"

INLINE = False            # tests: build in the calling thread


class ExportFailed(RuntimeError):
    """The export stopped. The message is for the owner."""


# ══════════════════════════════════════════════════════════════════════════════
# Reading
# ══════════════════════════════════════════════════════════════════════════════


def _no_table(exc: Exception, table: str) -> bool:
    """This database has no such table (its migration has not been run). Only
    the table: a missing COLUMN is a mistake here, and must not read as "this
    owner has none"."""
    text = str(exc)
    if "42703" in text or "column" in text.lower():
        return False
    return table in text and ("PGRST205" in text or "42P01" in text or "Could not find the table" in text
                              or ("relation" in text and "does not exist" in text))


def _read(run, what: str):
    """One read, tried three times: a dropped connection is not a failed export."""
    for attempt in range(3):
        try:
            return getattr(run(), "data", None) or []
        except Exception as exc:  # noqa: BLE001
            if exc.__class__ is ExportFailed or "PGRST205" in str(exc) or "42P01" in str(exc) or attempt == 2:
                raise
            log.info("[export] %s: read again after %s", what, exc)
            time.sleep(0.5 * (attempt + 1))


def pages(db, table: str, tenant: str, *, owner: str = "user_id", order: str = "created_at",
          desc: bool = False, key: str | None = "id"):
    """Every row of `table` this owner has, a page at a time.

    A row recorded while the export runs moves the others along by one, and the
    row on the edge of a page then comes back twice. Each is given out once."""
    seen: set = set()
    start = 0
    while True:
        def run():
            q = db.table(table).select("*").eq(owner, tenant).order(order, desc=desc)
            if key and key != order:
                q = q.order(key, desc=desc)
            return q.range(start, start + PAGE - 1).execute()
        try:
            rows = _read(run, table)
        except Exception as exc:
            if _no_table(exc, table):
                log.info("[export] %s is not on this database", table)
                return
            log.error("[export] %s could not be read: %s", table, exc)
            raise ExportFailed("Part of your records could not be read just now, so the export was stopped "
                               "rather than give you a file with a piece missing. Please try again.") from exc
        for row in rows:
            mark = row.get(key) if key else None
            if mark is not None:
                if mark in seen:
                    continue
                seen.add(mark)
            yield row
        if len(rows) < PAGE:
            return
        start += len(rows)


# ══════════════════════════════════════════════════════════════════════════════
# The plain sheets: one table, one sheet
# ══════════════════════════════════════════════════════════════════════════════


def _biz(row, x):
    return x.businesses.get(row.get("business_id")) or ""


def _named(kind: str, field: str):
    return lambda row, x: x.names.get(kind, {}).get(row.get(field)) or ""


def _guest_id(row, x):
    """The guest's ID number, unsealed. The owner can reveal it in the app too."""
    import field_crypto
    sealed = row.get("id_document_number")
    if not sealed:
        return ""
    try:
        return field_crypto.decrypt(sealed)
    except Exception as exc:  # noqa: BLE001 — a lost key must be seen, not read as "no ID"
        log.error("[export] guest %s: ID could not be opened: %s", row.get("id"), exc)
        x.problem("Guests", f"the ID number of {row.get('full_name') or 'a guest'} could not be opened")
        return "on file, could not be opened"


def _stay(row, x):
    who = row.get("guest_name") or x.names.get("guest", {}).get(row.get("guest_id")) or "Guest"
    return f"{row.get('reference') or who}, {in_words(row.get('check_in'))}"


BUSINESS = ("Business", "text", _biz)
ADDED = ("Added on", "when", "created_at")

# title, table, columns (heading, kind, field or function), then how to read it.
# `label` names each row so a later sheet can say "Room 4" and not an id.
SHEETS = (
    dict(title="Customers & suppliers", table="parties", order="name", columns=(
        ("Name", "text", "name"), BUSINESS, ("Kind", "text", "kind"), ("Phone", "text", "phone"),
        ("Email", "text", "email"), ("Notes", "long", "notes"), ("First seen", "day", "first_seen_at"),
        ("Last seen", "day", "last_seen_at"), ADDED)),
    dict(title="Invoice payments", table="invoice_payments", columns=(
        ("Date", "when", "created_at"), ("Invoice", "text", _named("invoice", "invoice_id")),
        ("Amount", "money", "amount"), ("Currency", "text", "currency"), ("Status", "text", "status"),
        ("Network", "text", "network"), ("Payer phone", "text", "payer_phone"),
        ("Reference", "text", "reference"))),
    dict(title="Products & stock", table="products", order="name", columns=(
        ("Name", "text", "name"), BUSINESS, ("SKU", "text", "sku"), ("Category", "text", "category"),
        ("Unit", "text", "unit"), ("Buy price", "money", "buy_price"), ("Sell price", "money", "sell_price"),
        ("Opening stock", "num", "opening_stock"), ("Reorder level", "num", "reorder_level"),
        ("Supplier", "text", "supplier"), ADDED)),
    dict(title="Staff", table="employees", order="created_at", label=("employee", lambda r, x: r.get("name")), columns=(
        ("Name", "text", "name"), BUSINESS, ("Position", "text", "position"), ("Type", "text", "employment_type"),
        ("Status", "text", "status"), ("Started", "day", "start_date"), ("Left", "day", "end_date"),
        ("Contract ends", "day", "contract_end"), ("Date of birth", "day", "date_of_birth"),
        ("Phone", "text", "phone"), ("Email", "text", "email"), ("NRC", "text", "nrc"), ("TPIN", "text", "tpin"),
        ("NAPSA number", "text", "napsa_number"), ("NHIMA number", "text", "nhima_number"),
        ("Basic pay", "money", "basic_pay"), ("Allowances", "money", "allowances"),
        ("Hourly rate", "money", "hourly_rate"), ("Currency", "text", "currency"), ("Pay day", "num", "pay_day"),
        ("Loan owed", "money", "loan_balance"), ("Loan a month", "money", "loan_monthly"),
        ("Notes", "long", "notes"), ADDED)),
    dict(title="Properties", table="properties", label=("property", lambda r, x: r.get("name")), columns=(
        ("Name", "text", "name"), BUSINESS, ("Address", "long", "address"), ("Status", "text", "status"),
        ("Description", "long", "description"), ("Latitude", "text", "latitude"), ("Longitude", "text", "longitude"),
        ADDED)),
    dict(title="Rooms", table="units", label=("unit", lambda r, x: r.get("unit_name")), columns=(
        ("Room", "text", "unit_name"), ("Property", "text", _named("property", "property_id")),
        ("Bedrooms", "num", "bedrooms"), ("Bathrooms", "num", "bathrooms"), ("Most guests", "num", "max_guests"),
        ("Price a night", "money", "base_nightly_rate"), ("Currency", "text", "currency"),
        ("Amenities", "long", lambda r, x: in_words(r.get("amenities"))),
        ("Photos", "long", lambda r, x: in_words(r.get("photos"))), ADDED), shown=("amenities", "photos")),
    dict(title="Guests", table="guests", label=("guest", lambda r, x: r.get("full_name")), columns=(
        ("Name", "text", "full_name"), ("Phone", "text", "phone"), ("Email", "text", "email"),
        ("Nationality", "text", "nationality"), ("ID type", "text", "id_document_type"),
        ("ID number", "text", _guest_id), ("Stays", "num", "stay_count"),
        ("Notes", "long", "notes"), ADDED), shown=("id_document_number",)),
    dict(title="Bookings", table="bookings", order="check_in", desc=True, label=("booking", _stay), columns=(
        ("Check in", "day", "check_in"), ("Check out", "day", "check_out"), ("Reference", "text", "reference"),
        ("Room", "text", _named("unit", "unit_id")),
        ("Guest", "text", lambda r, x: r.get("guest_name") or _named("guest", "guest_id")(r, x)),
        ("Guest phone", "text", "guest_phone"), ("Guest email", "text", "guest_email"),
        ("Guests", "num", "guests_count"), ("Status", "text", "status"), ("Total", "money", "total_amount"),
        ("Deposit", "money", "deposit_amount"), ("Currency", "text", "currency"),
        ("Payment", "text", "payment_status"), ("Paid by", "text", "payment_method"), ("Came from", "text", "source"),
        ("Guest's message", "long", "guest_notes"), ("Your notes", "long", "source_notes"),
        ("Booked on", "when", "created_at"), ("Confirmed on", "when", "confirmed_at"),
        ("Cancelled on", "when", "cancelled_at"), ("Declined on", "when", "declined_at")), shown=("guest_name",)),
    dict(title="Booking payments", table="booking_payments", columns=(
        ("Date", "when", "created_at"), ("Booking", "text", _named("booking", "booking_id")),
        ("Amount", "money", "amount"), ("Currency", "text", "currency"), ("Status", "text", "status"),
        ("Network", "text", "network"), ("Payer phone", "text", "payer_phone"),
        ("Reference", "text", "reference"))),
    dict(title="Room costs", table="hospitality_expenses", columns=(
        ("Date", "day", lambda r, x: r.get("date_incurred") or r.get("created_at")),
        ("Property", "text", _named("property", "property_id")), ("Room", "text", _named("unit", "unit_id")),
        ("Category", "text", "category"), ("Amount", "money", "amount"), ("Currency", "text", "currency"),
        ("Description", "long", "description"), ("Receipt", "long", "receipt_url"), ADDED), shown=("date_incurred",)),
    dict(title="Housekeeping", table="housekeeping_tasks", columns=(
        ("Due", "day", "due_date"), ("Room", "text", _named("unit", "unit_id")), ("Task", "text", "task_type"),
        ("Given to", "text", "assigned_to"), ("Status", "text", "status"), ("Notes", "long", "notes"), ADDED)),
    dict(title="Guest reviews", table="reviews", columns=(
        ("Date", "day", lambda r, x: r.get("review_date") or r.get("created_at")),
        ("Room", "text", _named("unit", "unit_id")), ("Reviewer", "text", "reviewer_name"),
        ("Rating", "num", "rating"), ("Review", "long", "review_text"), ("Your reply", "long", "response_text"),
        ("From", "text", "source"), ADDED), shown=("review_date",)),
    dict(title="Room price rules", table="rate_rules", columns=(
        ("Room", "text", _named("unit", "unit_id")), ("Rule", "text", "rule_type"), ("From", "day", "start_date"),
        ("To", "day", "end_date"), ("Change by", "num", "adjustment_value"), ("Change is", "text", "adjustment_type"),
        ("On", "text", lambda r, x: in_words(r.get("active"))), ADDED), shown=("active",)),
    dict(title="Booking channels", table="channels", columns=(
        ("Room", "text", _named("unit", "unit_id")), ("Channel", "text", "channel_type"),
        ("Listing", "text", "external_listing_id"), ("Calendar link", "long", "ical_import_url"),
        ("Last checked", "when", "last_synced_at"), ADDED)),
    dict(title="Guest messages", table="messages_log", columns=(
        ("Date", "when", "sent_at"), ("Booking", "text", _named("booking", "booking_id")),
        ("Channel", "text", "channel"), ("Direction", "text", "direction"), ("Message", "long", "body"),
        ("Delivery", "text", "delivery_status")), shown=("created_at",)),
    dict(title="Referral partners", table="referral_partners",
         label=("partner", lambda r, x: r.get("name")), columns=(
        ("Name", "text", "name"), ("Kind", "text", "partner_type"), ("Contact", "text", "contact_info"),
        ("Code", "text", "referral_code"), ("Commission", "num", "commission_value"),
        ("Commission is", "text", "commission_type"), ADDED)),
    dict(title="Referrals", table="referral_events", columns=(
        ("Date", "day", lambda r, x: r.get("event_date") or r.get("created_at")),
        ("Partner", "text", _named("partner", "referral_partner_id")),
        ("Booking", "text", _named("booking", "booking_id")), ("What", "text", "event_type"),
        ("Value", "money", "value"), ADDED), shown=("event_date",)),
    dict(title="Schedule", table="schedule_items", order="starts_at", desc=True, columns=(
        ("Starts", "when", "starts_at"), ("Ends", "when", "ends_at"), BUSINESS, ("Kind", "text", "kind"),
        ("Title", "text", "title"), ("With", "text", "with_whom"), ("Where", "text", "location"),
        ("Amount", "money", "amount"), ("Status", "text", "status"), ("Notes", "long", "notes"), ADDED)),
    dict(title="Targets", table="budgets", order="month", columns=(
        ("Month", "month", "month"), BUSINESS, ("Target for", "text", "metric"), ("Target", "money", "target"), ADDED)),
    dict(title="Client searches", table="client_campaigns", label=("campaign", lambda r, x: r.get("name")), columns=(
        ("Name", "text", "name"), BUSINESS, ("Offer", "long", "offer"), ("Who it is for", "long", "who"),
        ("Problem it solves", "long", "pain"), ("Proof", "long", "proof"), ("Status", "text", "status"), ADDED)),
    dict(title="Possible clients", table="client_prospects", label=("prospect", lambda r, x: r.get("name")), columns=(
        ("Name", "text", "name"), BUSINESS, ("Search", "text", _named("campaign", "campaign_id")),
        ("Kind", "text", "kind"), ("Town", "text", "town"), ("Contact", "text", "contact_name"),
        ("Role", "text", "contact_role"), ("Phone", "text", "phone"), ("Email", "text", "email"),
        ("Website", "text", "website"), ("Stage", "text", "stage"), ("Fit", "num", "fit"),
        ("Summary", "long", "summary"), ("Notes", "long", "notes"), ("Last contacted", "when", "last_contacted_at"),
        ("Follow up on", "when", "next_followup_at"), ADDED)),
    dict(title="Client messages", table="client_messages", columns=(
        ("Written on", "when", "created_at"), ("Sent on", "when", "sent_at"), BUSINESS,
        ("Client", "text", _named("prospect", "prospect_id")), ("Direction", "text", "direction"),
        ("Channel", "text", "channel"), ("Status", "text", "status"), ("Subject", "text", "subject"),
        ("Message", "long", "body"))),
    dict(title="Finding clients setup", table="client_settings", columns=(
        BUSINESS, ("Sender", "text", "sender_name"), ("Role", "text", "sender_role"), ("Phone", "text", "phone"),
        ("Booking link", "long", "booking_link"), ("Facts", "long", "facts"), ADDED)),
    dict(title="Chat with AI-BOS", table="chat_messages", columns=(
        ("Date", "when", "created_at"), BUSINESS,
        ("Who", "text", lambda r, x: "You" if r.get("role") == "user" else "AI-BOS"), ("Message", "long", "content")),
        shown=("role",)),
    dict(title="What AI-BOS learned", table="business_memory", columns=(
        ("Kind", "text", "kind"), ("When it sees", "text", "key"),
        ("It uses", "long", lambda r, x: in_words(r.get("value"))), ("Times used", "num", "hits"),
        ("Learned on", "when", "created_at")), shown=("value",)),
    dict(title="Advice given", table="recommendations", columns=(
        ("Date", "when", "created_at"), ("Advice", "text", "title"), ("Why", "long", "rationale"),
        ("Priority", "text", "priority"), ("Status", "text", "status"), ("Acted on", "when", "acted_at"))),
    dict(title="Jobs AI-BOS did", table="ai_actions", columns=(
        ("Date", "when", "created_at"), BUSINESS, ("What", "long", "said"), ("Status", "text", "status"),
        ("Decided on", "when", "decided_at"))),
    dict(title="Forecasts made", table="forecast_snapshots", order="made_at", columns=(
        ("Made on", "when", "made_at"), BUSINESS, ("For", "month", "month"), ("Kind", "text", "kind"),
        ("Low", "money", "p10"), ("Most likely", "money", "p50"), ("High", "money", "p90"))),
    dict(title="Notices", table="notifications", columns=(
        ("Date", "when", "created_at"), ("Notice", "text", "title"), ("Message", "long", "body"),
        ("Read on", "when", "read_at"))),
    dict(title="Team", table="business_members", owner="owner_id", order="invited_at", columns=(
        ("Email", "text", "email"), ("Role", "text", "role"), ("Status", "text", "status"),
        ("Invited on", "when", "invited_at"), ("Joined on", "when", "accepted_at")), shown=("owner_id", "created_at")),
    dict(title="Card subscription", table="card_subscriptions", key="subscription_id", columns=(
        ("Started", "when", "created_at"), ("Plan", "text", "plan"), ("Billing", "text", "billing"),
        ("Amount", "money", "amount"), ("Currency", "text", "currency"), ("Status", "text", "status"),
        ("Paid until", "when", "period_end")), shown=("subscription_id", "customer_id", "price_id", "environment", "event_at")),
    dict(title="Payments to AI-BOS", table="subscription_payments", key="reference", columns=(
        ("Date", "when", "created_at"), ("Plan", "text", "plan"), ("Billing", "text", "billing"),
        ("Amount", "money", "amount"), ("Currency", "text", "currency"), ("Status", "text", "status"),
        ("Network", "text", "network"), ("Payer phone", "text", "payer_phone"), ("Reference", "text", "reference"))),
    dict(title="Your review of AI-BOS", table="aibos_reviews", columns=(
        ("Date", "when", "created_at"), ("Stars", "num", "rating"), ("Review", "long", "body"), ("Name", "text", "name"))),
)

# Read by the steps below, not by the list above.
OTHER_TABLES = ("businesses", "profiles", "business_events", "business_events_archive", "business_state",
                "invoices", "payroll_runs", "payslips", "business_interviews", "cabinet_files")

# Left out on purpose. The reasons are in READ ME FIRST.txt.
LEFT_OUT = {
    "payment_accounts": "the business's payment keys",
    "push_subscriptions": "addresses of phones and computers that get alerts",
    "ai_autopilot": "switches, not records",
    "usage_events": "AI-BOS's own counts of use",
    "admin_audit": "AI-BOS's own support log",
    "function_proposals": "AI-BOS's own development notes",
}


# ══════════════════════════════════════════════════════════════════════════════
# Building
# ══════════════════════════════════════════════════════════════════════════════


class _Export:
    """What the steps share while one export is built."""

    def __init__(self, db, tenant: str, zf: zipfile.ZipFile, job: "Job", memory_uploads: dict):
        self.db, self.tenant, self.zf, self.job = db, tenant, zf, job
        self.memory_uploads = memory_uploads
        self.businesses: dict = {}
        self.names: dict = {}
        self.counts: list = []                 # (sheet or folder, how many)
        self.problems: list = []
        self.owner_name = ""
        self._used: set = set()
        self.book = exports.Book("AI-BOS records")

    def problem(self, where: str, what: str) -> None:
        self.problems.append(f"{where}: {what}.")

    def put(self, folder: str, name: str, content: bytes) -> str:
        """Add one file under a name that is safe on any computer and not
        taken. An uploaded file's name is whatever its sender typed."""
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", str(name or "")).strip(" .") or "file"
        stem, ext = os.path.splitext(name)
        stem, ext = stem[:100].rstrip(" ."), ext[:12]
        path, n = f"{folder}/{stem}{ext}", 1
        while path.lower() in self._used:
            n += 1
            path = f"{folder}/{stem} ({n}){ext}"
        self._used.add(path.lower())
        self.zf.writestr(path, content)
        return path

    def count(self, sheet) -> None:
        if sheet.rows:
            self.counts.append((sheet.title, sheet.rows))


def _plain(x: _Export, spec: dict) -> None:
    """One table as one sheet."""
    columns = spec["columns"]
    shown = {c[2] for c in columns if isinstance(c[2], str)} | set(spec.get("shown") or ()) | {"business_id"}
    sheet = x.book.sheet(spec["title"], [(h, k) for h, k, _ in columns] + [("Other details", "long")])
    label = spec.get("label")
    for row in pages(x.db, spec["table"], x.tenant, owner=spec.get("owner", "user_id"),
                     order=spec.get("order", "created_at"), desc=spec.get("desc", False), key=spec.get("key", "id")):
        sheet.add([row.get(src) if isinstance(src, str) else src(row, x) for _, _, src in columns]
                  + [leftovers(row, shown)])
        if label:
            x.names.setdefault(label[0], {})[row.get("id")] = label[1](row, x)
    x.count(sheet)


def _about(x: _Export) -> None:
    """The owner's profile and businesses, first, since later sheets name them."""
    for row in pages(x.db, "profiles", x.tenant, owner="id", order="id"):
        x.owner_name = row.get("business_name") or row.get("full_name") or ""
        sheet = x.book.sheet("Your account", (("What", "text"), ("Details", "long")))
        for k, v in row.items():
            words = leftovers({k: v}, ())
            if words:
                sheet.add([k.replace("_", " ").capitalize(), words.split(": ", 1)[-1]])
        x.count(sheet)
    sheet = x.book.sheet("Businesses", (("Name", "text"), ("Industry", "text"), ("Currency", "text"),
                                        ("Main one", "text"), ("Added on", "when")))
    for row in pages(x.db, "businesses", x.tenant, owner="owner_id"):
        x.businesses[row.get("id")] = row.get("name") or "Business"
        sheet.add([row.get("name"), row.get("industry"), row.get("currency"),
                   in_words(bool(row.get("is_default"))), row.get("created_at")])
    x.count(sheet)


def _entries(x: _Export) -> None:
    """The ledger, and the entries that were removed from it."""
    head = exports.LEDGER[:1] + (("Business", "text"),) + exports.LEDGER[1:]
    live = x.book.sheet("Ledger", head + (("Corrections", "long"),))
    gone = x.book.sheet("Removed entries", head + (("Corrections", "long"), ("Removed on", "when"), ("Why", "long")))

    def row(e):
        r = exports.ledger_row(e)
        return r[:1] + [_biz(e, x)] + r[1:] + [_corrections(e)]
    for e in pages(x.db, "business_events", x.tenant, order="occurred_at", desc=True):
        if e.get("status") == "void":
            last = next((a for a in reversed(e.get("audit") or [])
                         if isinstance(a, dict) and a.get("action") == "voided"), {})
            gone.add(row(e) + [last.get("at"), last.get("note")])
        else:
            live.add(row(e))
    x.count(live)
    x.count(gone)
    # "Start fresh" keeps what it cleared for 30 days (migration 0017).
    cleared = x.book.sheet("Cleared entries", head + (("Corrections", "long"), ("Cleared on", "when")))
    for e in pages(x.db, "business_events_archive", x.tenant, order="archive_row_id", key="archive_row_id"):
        cleared.add(row(e) + [e.get("archived_at")])
    x.count(cleared)


def _corrections(e: dict) -> str:
    """{'when': {'amount': {'from': 90, 'to': 900}}} as '02 Jul 2026 10:00 amount from 90 to 900'."""
    out = []
    for at, changes in (e.get("corrections") or {}).items():
        said = []
        for field, c in (changes.items() if isinstance(changes, dict) else ()):
            said.append(f"{field.replace('_', ' ')} from {in_words(c.get('from')) or 'nothing'} to "
                        f"{in_words(c.get('to')) or 'nothing'}" if isinstance(c, dict) else
                        f"{field.replace('_', ' ')}: {in_words(c)}")
        out.append(f"{in_words(at)} {', '.join(said)}".strip())
    return " | ".join(out)


def _profit(x: _Export) -> None:
    months = x.book.sheet("Monthly profit", (("Month", "month"), ("Business", "text"), ("Currency", "text"))
                          + exports.PNL[1:])
    stands = x.book.sheet("Where things stand", (
        ("Business", "text"), ("Currency", "text"), ("Opening cash", "money"), ("Cash", "money"),
        ("Owed to you", "money"), ("You owe", "money"), ("Stock value", "money"), ("Assets", "money"),
        ("Loans owed", "money"), ("Last entry", "day")))
    for bid in list(x.businesses) or [None]:
        try:
            s = twin.get_state(x.db, x.tenant, bid)
        except Exception as exc:
            log.error("[export] totals could not be read: %s", exc)
            raise ExportFailed("Your totals could not be read just now. Please try again.") from exc
        who = x.businesses.get(bid) or x.owner_name
        for values, total in exports.pnl_rows(s.get("monthly") or []):
            months.add(values[:1] + [who, s.get("currency")] + values[1:], bold=total)
        stands.add([who, s.get("currency"), s.get("opening_cash"), s.get("cash"), s.get("receivables"),
                    s.get("payables"), s.get("inventory_value"), s.get("assets_value"), s.get("liabilities"),
                    s.get("last_event_at")])
    x.count(months)
    x.count(stands)


_INVOICE = (("Number", "text", "number"), ("Issued", "day", "issued_at"), ("Due", "day", "due_at"),
            ("Paid on", "day", "paid_at"), BUSINESS, ("Customer", "text", "customer_name"),
            ("Total", "money", "total"), ("Currency", "text", "currency"), ("Status", "text", "status"),
            ("Your notes", "long", "notes"), ADDED)


def _invoices(x: _Export) -> None:
    sheet = x.book.sheet("Invoices", [(h, k) for h, k, _ in _INVOICE])
    lines = x.book.sheet("Invoice lines", (("Invoice", "text"), ("Issued", "day"), ("Customer", "text"),
                                           ("Description", "long"), ("Quantity", "num"), ("Price each", "money"),
                                           ("Line total", "money"), ("Currency", "text")))
    made = 0
    for inv in pages(x.db, "invoices", x.tenant):
        x.names.setdefault("invoice", {})[inv.get("id")] = inv.get("number")
        sheet.add([inv.get(src) if isinstance(src, str) else src(inv, x) for _, _, src in _INVOICE])
        for ln in inv.get("lines") or []:
            qty, price = exports._num(ln.get("qty")), exports._num(ln.get("unit_price"))
            lines.add([inv.get("number"), inv.get("issued_at") or inv.get("created_at"), inv.get("customer_name"),
                       ln.get("description"), qty, price, round(qty * price, 2), inv.get("currency")])
        try:
            content, ext = invoice_document(inv, x.businesses.get(inv.get("business_id")) or x.owner_name)
            x.put("Invoices", f"{inv.get('number')} {inv.get('customer_name')}.{ext}", content)
            made += 1
        except Exception as exc:  # noqa: BLE001 — its figures are in the sheets either way
            log.error("[export] invoice %s: no PDF: %s", inv.get("id"), exc)
            x.problem("Invoices", f"{inv.get('number')} could not be made into a PDF. Its figures are in Your records.xlsx")
    x.count(sheet)
    x.count(lines)
    if made:
        x.counts.append(("Invoices folder", made))


def invoice_document(inv: dict, business: str | None) -> tuple[bytes, str]:
    """An invoice as its customer sees it: (content, 'pdf' or 'txt'). The
    owner's private notes are not on it, as they are not on the payment page
    (invoices.public_view)."""
    import pdfdoc
    sym = "K" if (inv.get("currency") or "ZMW") == "ZMW" else f"{inv.get('currency')} "

    def money(v):
        return f"{sym}{exports._num(v):,.2f}"
    status = inv.get("status") or "draft"
    issued = in_words(as_day(inv.get("issued_at") or inv.get("created_at")).isoformat())
    facts = [("To", inv.get("customer_name") or "Customer"), ("Issued" if inv.get("issued_at") else "Written", issued),
             ("Due", in_words(as_day(inv.get("due_at")).isoformat()) if inv.get("due_at") else "On receipt"),
             ("Total", money(inv.get("total")))]
    rows = [[ln.get("description"), f"{exports._num(ln.get('qty')):g}", money(ln.get("unit_price")),
             money(exports._num(ln.get("qty")) * exports._num(ln.get("unit_price")))] for ln in inv.get("lines") or []]
    rows.append(["Total", "", "", money(inv.get("total"))])
    blocks = [("table", {"cols": [("Description", 90, "l"), ("Quantity", 20, "r"), ("Price each", 30, "r"),
                                  ("Amount", 34, "r")], "rows": rows, "strong": [len(rows) - 1]})]
    said = {"draft": "Draft: not sent to the customer.", "cancelled": "This invoice was cancelled."}.get(status)
    if status == "paid":
        said = "Paid" + (f" on {in_words(as_day(inv['paid_at']).isoformat())}." if inv.get("paid_at") else ".")
    if said:
        blocks.append(("p", said))
    title, sub = f"Invoice {inv.get('number')}", [business] if business else []
    if pdfdoc.available():
        return pdfdoc.report(title, blocks, sub=sub, facts=facts), "pdf"
    return pdfdoc.report_text(title, blocks, sub=sub + [f"{k}: {v}" for k, v in facts]).encode("utf-8"), "txt"


_SLIP = (("Basic", "basic"), ("Allowances", "allowances"), ("Overtime", "overtime_pay"),
         ("Holiday pay", "holiday_pay"), ("Extra pay", "extra_pay"), ("Leave paid", "leave_pay"), ("Gross", "gross"),
         ("NAPSA (employee)", "napsa_employee"), ("NHIMA (employee)", "nhima_employee"), ("PAYE", "paye"),
         ("Loan repaid", "loan_deduction"), ("Other deductions", "other_deductions"),
         ("Gratuity paid", "gratuity_paid"), ("Take-home pay", "net"), ("NAPSA (employer)", "napsa_employer"),
         ("NHIMA (employer)", "nhima_employer"), ("Skills levy", "sdl"), ("Gratuity set aside", "gratuity_accrued"),
         ("Cost to employer", "employer_cost"))


def _payroll(x: _Export) -> None:
    import payroll
    import payroll_papers
    runs, staff = {}, {}
    sheet = x.book.sheet("Pay runs", (("Month", "month"), ("Paid on", "day"), ("Business", "text"), ("Currency", "text"),
                                      ("Status", "text"), ("Totals", "long"), ("Made on", "when")))
    for r in pages(x.db, "payroll_runs", x.tenant, order="period", desc=True):
        runs[r.get("id")] = r
        sheet.add([r.get("period"), r.get("pay_date"), _biz(r, x), r.get("currency"), r.get("status"),
                   in_words(r.get("totals")), r.get("created_at")])
    x.count(sheet)
    if runs:
        staff = {e.get("id"): e for e in pages(x.db, "employees", x.tenant)}
    employer = payroll.get_employer(x.db, x.tenant)
    slips = x.book.sheet("Payslips", (("Month", "month"), ("Paid on", "day"), ("Employee", "text"))
                         + tuple((h, "money") for h, _ in _SLIP)
                         + (("Sent on", "when"), ("Sent by", "text"), ("Other details", "long")))
    shown = {f for _, f in _SLIP} | {"period", "pay_date", "employee_name", "sent_at", "sent_via", "breakdown",
                                     "created_at", "employee_id", "run_id"}
    made = 0
    for raw in pages(x.db, "payslips", x.tenant, order="period", desc=True):
        s = payroll.hydrate_slip(raw)
        run = runs.get(s.get("run_id")) or {}
        s["pay_date"], s["period"] = run.get("pay_date"), s.get("period") or run.get("period")
        who = s.get("employee_name") or (staff.get(s.get("employee_id")) or {}).get("name") or "Employee"
        slips.add([s.get("period"), s.get("pay_date"), who] + [s.get(f) for _, f in _SLIP]
                  + [s.get("sent_at"), s.get("sent_via"), leftovers(s, shown)])
        try:
            er = {**employer, "name": x.businesses.get(run.get("business_id")) or employer.get("name")}
            content, _, name = payroll_papers.render(payroll_papers.payslip_doc(s, staff.get(s.get("employee_id")), er))
            x.put(f"Payslips/{str(s.get('period') or 'No month')[:7]}", who + os.path.splitext(name)[1], content)
            made += 1
        except Exception as exc:  # noqa: BLE001 — its figures are in the sheet either way
            log.error("[export] payslip %s: no PDF: %s", raw.get("id"), exc)
            x.problem("Payslips", f"{who} for {s.get('period')} could not be made into a PDF. The figures are in Your records.xlsx")
    x.count(slips)
    if made:
        x.counts.append(("Payslips folder", made))


def _interview(x: _Export) -> None:
    """What the owner told AI-BOS about the business, question by question."""
    import interview
    asked = {q["id"]: q.get("label") or q["id"] for q in interview.QUESTIONS}
    sheet = x.book.sheet("About your business", (("Business", "text"), ("Question", "text"), ("Your answer", "long"),
                                                 ("Last changed", "when")))
    for row in pages(x.db, "business_interviews", x.tenant, order="started_at"):
        for k, v in (row.get("answers") or {}).items():
            if in_words(v):
                sheet.add([_biz(row, x), asked.get(k, str(k).replace("_", " ").capitalize()), in_words(v),
                           row.get("updated_at")])
    x.count(sheet)


def _uploads(x: _Export) -> None:
    """The files they gave AI-BOS, one in memory at a time."""
    import cabinet_store
    sheet = x.book.sheet("Uploaded files", (("Uploaded on", "when"), ("File", "text"), ("Kind", "text"),
                                            ("Sheets in it", "long"), ("In this ZIP as", "long")))
    rows = {r.get("id"): r for r in pages(x.db, "cabinet_files", x.tenant)}
    for cid, entry in x.memory_uploads.items():        # kept in memory only (storage was down)
        rows.setdefault(cid, {"id": cid, **{k: entry.get(k) for k in ("name", "file_type", "sheets")}})
    added, size = 0, 0
    for cid, row in rows.items():
        name, where = row.get("name") or "Upload", "not included, see READ ME FIRST.txt"
        if size >= MAX_UPLOAD_BYTES:
            x.problem("Uploaded files", f"{name} was left out because the ZIP would be too large to download")
        else:
            # load() answers None for a dropped connection as well as for a file
            # that is not there, so it is asked twice before the file is given up.
            entry = (x.memory_uploads.get(cid) or cabinet_store.load(x.db, cid, x.tenant)
                     or cabinet_store.load(x.db, cid, x.tenant) or {})
            content = entry.get("content")
            if isinstance(content, (bytes, bytearray)):
                if not os.path.splitext(name)[1] and row.get("file_type"):
                    name = f"{name}.{str(row['file_type']).lstrip('.')}"
                where = x.put("Uploaded files", name, bytes(content))
                added, size = added + 1, size + len(content)
            else:
                x.problem("Uploaded files", f"{name} could not be fetched from storage. Make the export again, and contact us if it is still missing")
            del entry, content
        sheet.add([row.get("created_at"), name, row.get("file_type"), in_words(row.get("sheets")), where])
    x.count(sheet)
    if added:
        x.counts.append(("Uploaded files folder", added))


def _contents(x: _Export) -> None:
    """The first sheet: what is in the workbook and how much of it."""
    sheet = x.book.sheet("Contents", (("Sheet", "text"), ("Lines", "num")))
    for title, n in x.counts:
        if not title.endswith(" folder"):
            sheet.add([title, n])
    if sheet.ws is not None:
        ws = x.book.wb._sheets
        ws.insert(0, ws.pop())
        x.book.wb.active = 0


def _read_me(x: _Export, today) -> str:
    who = x.owner_name or "your business"
    lines = [f"AI-BOS: everything recorded for {who}", f"Made on {today.strftime('%d %B %Y')}", "",
             "WHAT IS HERE", "",
             "Your records.xlsx has a sheet for each kind of record, every line with its date.",
             "Where you have more than one business, all of them are here and a Business column says which."]
    folders = [(t[:-len(" folder")], n) for t, n in x.counts if t.endswith(" folder")]
    lines += [f"{t} has {n} file{'' if n == 1 else 's'}." for t, n in folders]
    lines += ["", "HOW MUCH", ""]
    lines += [f"  {t}: {n:,}" for t, n in x.counts if not t.endswith(" folder")] or ["  Nothing has been recorded yet."]
    if x.problems:
        lines += ["", "COULD NOT BE ADDED", ""] + [f"  {p}" for p in x.problems]
    lines += ["", "NOT IN THIS FILE, ON PURPOSE", "",
              "  Your payment keys, and the private links that let whoever holds them act for your business.",
              "  Entries cleared with Start fresh more than 30 days ago. They were deleted then.",
              "  Files and chats your team made under their own sign-in. Those are in their accounts.",
              "  What AI-BOS keeps to run itself: counts of use and which phones get alerts.",
              "", "KEEP THIS FILE SAFE", "",
              "  It holds what your staff earn and your customers' and guests' private details, ID numbers included.",
              "  Share it only with someone you would show all of that to.", ""]
    return "\r\n".join(lines)                       # Notepad's line endings


def _steps() -> list:
    plain = {s["table"]: s for s in SHEETS}

    def only(*tables):
        return lambda x: [_plain(x, plain[t]) for t in tables]
    rooms = ("properties", "units", "guests", "bookings", "booking_payments", "hospitality_expenses",
             "housekeeping_tasks", "reviews", "rate_rules", "channels", "messages_log", "referral_partners",
             "referral_events")
    people = ("parties",)
    done = {*rooms, *people, "invoice_payments", "products", "employees", "chat_messages"}
    return [("your businesses", _about), ("your entries", _entries), ("your monthly profit", _profit),
            ("customers and suppliers", only(*people)), ("your invoices", _invoices),
            ("invoice payments", only("invoice_payments")), ("your stock", only("products")),
            ("your staff", only("employees")), ("payslips", _payroll), ("rooms and bookings", only(*rooms)),
            ("your chats", only("chat_messages")), ("what you told AI-BOS", _interview),
            ("everything else", only(*[t for t in plain if t not in done])), ("your uploaded files", _uploads)]


def build(db, tenant: str, target, job: "Job | None" = None, memory_uploads: dict | None = None) -> _Export:
    """Write the whole ZIP to `target` (a path or a file)."""
    job = job or Job(tenant)
    steps = _steps()
    job.total = len(steps) + 1
    today = datetime.now(timezone.utc).astimezone(exports._LUSAKA)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        x = _Export(db, tenant, zf, job, memory_uploads or {})
        try:
            for i, (label, step) in enumerate(steps):
                job.step, job.done = label, i
                step(x)
            job.step, job.done = "the finished file", len(steps)
            _contents(x)
            # The workbook goes through a file on disk: it is the largest piece
            # and the machine is small.
            with tempfile.TemporaryFile(prefix=_PREFIX) as tmp:
                x.book.save(tmp)
                tmp.seek(0)
                with zf.open("Your records.xlsx", "w") as out:
                    while chunk := tmp.read(1 << 20):
                        out.write(chunk)
        except BaseException:
            x.book.discard()
            raise
        zf.writestr("READ ME FIRST.txt", _read_me(x, today).encode("utf-8-sig"))
    return x


# ══════════════════════════════════════════════════════════════════════════════
# The job
# ══════════════════════════════════════════════════════════════════════════════


class Job:
    def __init__(self, tenant: str):
        self.id = uuid.uuid4().hex
        self.tenant = tenant
        self.state = "waiting"                 # waiting | working | ready | failed
        self.step, self.done, self.total = "", 0, 1
        self.path: str | None = None
        self.size = 0
        self.filename = "AI-BOS records.zip"
        self.error: str | None = None
        self.problems: list = []
        self.ends: float | None = None         # when the finished file is deleted

    def public(self) -> dict:
        """What the screen is told. Never the path."""
        return {"id": self.id, "state": self.state, "step": self.step,
                "percent": 100 if self.state == "ready" else int(100 * self.done / max(1, self.total)),
                "size": self.size, "filename": self.filename, "error": self.error, "problems": self.problems,
                "minutes_left": max(0, int((self.ends - time.time()) // 60)) if self.ends else None}


_JOBS: dict[str, Job] = {}
_LOCK = threading.Lock()
_ONE_AT_A_TIME = threading.Lock()


def _drop(job: Job | None) -> None:
    """Delete a job's file. The records in it are private, so it is not left lying about."""
    if job and job.path:
        try:
            os.unlink(job.path)
        except OSError:
            pass
        job.path = None


def _sweep() -> None:
    """Forget finished exports past their time, and any file a crash left behind."""
    now = time.time()
    with _LOCK:
        for tenant, job in list(_JOBS.items()):
            if job.ends and now > job.ends:
                _drop(job)
                del _JOBS[tenant]
    for path in glob.glob(os.path.join(tempfile.gettempdir(), f"{_PREFIX}*.zip")):
        try:
            if now - os.path.getmtime(path) > 2 * KEEP_SECONDS:
                os.unlink(path)
        except OSError:
            pass


def start(get_db, tenant: str, memory_uploads: dict | None = None) -> dict:
    """Begin an export, or report the one already being built: pressing the
    button twice must not build it twice."""
    _sweep()
    with _LOCK:
        job = _JOBS.get(tenant)
        if job and job.state in ("waiting", "working"):
            return job.public()
        _drop(job)
        job = _JOBS[tenant] = Job(tenant)
    if INLINE:
        _run(get_db, job, memory_uploads)
    else:
        threading.Thread(target=_run, args=(get_db, job, memory_uploads), name="full-export", daemon=True).start()
    return job.public()


def _run(get_db, job: Job, memory_uploads: dict | None) -> None:
    with _ONE_AT_A_TIME:
        job.state = "working"
        began = time.time()
        fd, job.path = tempfile.mkstemp(prefix=_PREFIX, suffix=".zip")   # readable by this process only
        try:
            with os.fdopen(fd, "wb") as out:
                x = build(get_db(), job.tenant, out, job, memory_uploads)
            stem = re.sub(r"[^A-Za-z0-9 \-]+", "", x.owner_name).strip()[:50]
            day = datetime.now(timezone.utc).astimezone(exports._LUSAKA).date().isoformat()
            job.filename = f"{stem + ' ' if stem else ''}AI-BOS records {day}.zip"
            job.size, job.problems = os.path.getsize(job.path), x.problems
            job.ends = time.time() + KEEP_SECONDS
            job.state = "ready"
            if not INLINE:
                timer = threading.Timer(KEEP_SECONDS + 1, _sweep)
                timer.daemon = True
                timer.start()
            log.info("[export] %s: %d bytes in %.1fs, %d problem(s)", job.tenant, job.size,
                     time.time() - began, len(x.problems))
        except Exception as exc:  # noqa: BLE001 — the owner is told, whatever it was
            log.exception("[export] %s failed", job.tenant)
            _drop(job)
            job.error = str(exc) if isinstance(exc, ExportFailed) else \
                "The export could not be finished. Please try again."
            job.state = "failed"


def status(tenant: str) -> dict:
    _sweep()
    job = _JOBS.get(tenant)
    return job.public() if job else {"state": "none"}


def finished(tenant: str, job_id: str) -> Job | None:
    """This owner's finished export, if it is the one asked for and still here."""
    _sweep()
    job = _JOBS.get(tenant)
    return job if job and job.id == job_id and job.state == "ready" and job.path else None
