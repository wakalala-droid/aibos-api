"""
AI-BOS — Hospitality (short-let PMS) module.

Same discipline as payroll.py / schedule_items.py: a thin, tenant-scoped CRUD
layer over the Supabase tables in migration 0015, writing via the service-role
`db` (auth.py has already verified the caller). Pure validation/normalisation
helpers stay dependency-free and unit-testable; nothing here touches engine.py.

Phase 1 scope (this file, today):
  • properties CRUD  — the buildings.
  • units CRUD       — the lettable rooms. `units` is the SINGLE SOURCE OF TRUTH
                       for amenities / bed-bath / base rate; every OTA channel
                       later pulls from this one row. Editing it here is the fix
                       for the diverging-listing problem the client audit found.

Later phases (bookings→spine bridge, iCal sync, guests, housekeeping, reports)
land as additional helpers in this same module, mirroring how payroll grew.
"""

import logging
import re
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone

import nervous_system as nervous
import field_crypto

log = logging.getLogger("aibos.hospitality")


# ── Vocabularies (mirror the CHECK constraints in migration 0015) ────────────
PROPERTY_STATUSES = ("active", "inactive", "maintenance")

PROPERTY_EDITABLE = (
    "name", "address", "latitude", "longitude", "description", "status",
    # How the property writes to its guests (migration 0031). See guest_mail.py.
    "guest_emails_enabled", "guest_email_from_name", "guest_email_from",
    "guest_email_reply_to", "guest_contact_phone", "guest_payment_instructions",
    "guest_email_logo_url",
)
GUEST_EMAIL_FIELDS = PROPERTY_EDITABLE[6:]
GUEST_EMAILS_SETUP_NEEDED = (
    "Emails to guests are not set up on this database yet. "
    "Run migrations 0031_guest_emails.sql and 0032_guest_email_logo.sql in Supabase."
)
EMAIL_RE = re.compile(r"^[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[a-z]{2,}$", re.I)

UNIT_EDITABLE = (
    "unit_name", "bedrooms", "bathrooms", "max_guests", "amenities",
    "base_nightly_rate", "currency", "photos",
    # The handle the property's own website uses in a URL (migration 0027).
    # Separate from unit_name because a slug lives in links people have already
    # shared: renaming a unit must not break the public site.
    "public_slug",
)

GUEST_STATUSES = ()  # guests have no status enum
GUEST_ID_TYPES = ("passport", "national_id", "other")
GUEST_EDITABLE = (
    "full_name", "email", "phone", "id_document_type", "nationality",
    "notes", "vip_flag",
)

# Keep in lock-step with bookings_status_chk (migration 0029). test_booking_engine
# asserts the two match: a status Python accepts and Postgres rejects loses a real
# booking at the moment somebody presses the button.
BOOKING_STATUSES = ("confirmed", "pending", "cancelled", "completed", "no_show",
                    # Declined is not cancelled. Cancelled is a stay that was
                    # agreed and then called off; declined was never agreed to.
                    # Different conversation with the guest, different line in a
                    # report, and only one of them is ever a refund.
                    "declined")
PAYMENT_STATUSES = ("unpaid", "partial", "paid", "refunded")
# Statuses that physically occupy the unit and therefore block the calendar. A
# cancelled or no-show booking frees its dates for someone else.
BLOCKING_STATUSES = ("confirmed", "pending", "completed")

# How long an UNANSWERED request from a property's own website keeps its nights.
#
# A pending booking blocks the calendar, which is right: somebody is waiting for
# an answer and the nights must not be sold twice while they wait. But the
# public endpoint is open to the internet, so that same rule let anyone hold a
# property's entire calendar by sending requests and never coming back. The
# per-IP throttle caps the rate, not the damage: the holds it does allow last
# for ever, so they accumulate.
#
# A lapse fixes it without a scheduler and without ever discarding a real
# request. The booking stays in the owner's queue to be answered; it simply
# stops standing in the way of a paying guest after the owner has had a fair
# chance to answer it.
#
# Only WEBSITE requests lapse. An OTA block is ground truth about a stay that is
# already sold, and anything the owner typed in themselves is a decision they
# made. Neither is a stranger's claim on a room.
def _hold_hours() -> int:
    """Read at call time, not import time, so it can be tuned without a deploy."""
    import os
    try:
        return max(1, int(os.environ.get("PENDING_HOLD_HOURS") or 24))
    except (TypeError, ValueError):
        return 24


PENDING_HOLD_HOURS = _hold_hours()


class DatesUnavailable(ValueError):
    """Those dates are already taken on that unit.

    A subclass of ValueError so every existing `except ValueError` site keeps
    behaving, and its own type so the routes can answer 409 before the generic
    handler flattens it to 400. That difference is the whole bug an owner
    reported: a sold-out room and a malformed date were the same 400, so the
    website could not tell "somebody else got there first" from "the form is
    broken", and told the guest their booking had not been received.

    `public_message` is what a stranger may read. `args[0]` carries the dates of
    the clashing stay for the dashboard, and MUST NOT be returned on the public
    endpoint: those are another guest's arrival and departure.
    """

    def __init__(self, message: str, public_message: str,
                 check_in: str | None = None, check_out: str | None = None):
        super().__init__(message)
        self.public_message = public_message
        self.check_in = check_in
        self.check_out = check_out


class SetupRequired(Exception):
    """A migration this feature needs has not been run on this database.

    Distinct from ValueError, which means the caller asked for something that
    does not exist. This means WE are not finished, and the caller should be
    told that rather than shown a 500 or told their token is wrong.
    """
# Statuses that count a real stay for the guest's repeat/VIP history.
STAY_STATUSES = ("confirmed", "completed")
BOOKING_EDITABLE = (
    "unit_id", "guest_id", "channel_id", "check_in", "check_out", "guests_count",
    "status", "total_amount", "currency", "deposit_amount", "payment_status",
    "source_notes",
    # What the guest actually told us (migration 0029). All of this used to be
    # joined into one English sentence in source_notes that nothing read back,
    # so an owner could see that somebody wanted a room and almost nothing else.
    "reference", "source", "guest_name", "guest_email", "guest_phone",
    "organisation", "purpose", "arrival_time", "payment_method", "guest_notes",
    "quoted_total",
    # When the answer was given, and why.
    "confirmed_at", "declined_at", "cancelled_at", "decline_reason",
    # Money the owner kept when the stay was called off (migration 0035).
    "kept_amount",
)

BOOKING_SOURCES = ("direct", "website", "ota", "phone", "walk_in")

# Free-text fields off a website form. Trimmed and capped, never rejected: a
# marketing page adding a dropdown option must not cost somebody a real booking.
_BOOKING_TEXT_CAPS = {
    "reference": 40, "guest_name": 160, "guest_email": 160, "guest_phone": 40,
    "organisation": 120, "purpose": 40, "arrival_time": 40, "payment_method": 40,
    "guest_notes": 2000, "decline_reason": 500, "source_notes": 4000,
}

EXPENSE_CATEGORIES = (
    "utilities", "staff", "security", "cleaning_supplies", "maintenance",
    "marketing", "ota_commission", "other",
)
EXPENSE_EDITABLE = (
    "property_id", "unit_id", "category", "amount", "currency",
    "date_incurred", "description", "receipt_url",
)

CHANNEL_TYPES = ("direct", "booking_com", "airbnb", "ical_generic")
SYNC_STATUSES = ("ok", "error", "unconfigured")
CHANNEL_EDITABLE = (
    "channel_type", "external_listing_id", "ical_import_url",
)
# UID suffix on every VEVENT we export, so a feed we publish and an OTA re-imports
# is recognised as our own on the way back in and never double-counted.
#
# NOT the website address, and it must never change to match it. Booking.com and
# Airbnb already hold feeds stamped @aibos.app. Change this and every stay we
# exported comes back looking foreign: imported as a second block on the same
# nights, and exported again, round and round.
_ICAL_UID_DOMAIN = "aibos.app"


# ── Pure helpers ─────────────────────────────────────────────────────────────

def _num(v, d=0.0):
    try:
        out = float(v)
    except (TypeError, ValueError):
        return d
    return out if out == out and out not in (float("inf"), float("-inf")) else d   # NaN/inf are not numbers


def _int(v, d=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return d


def _clean_property(data: dict, partial: bool = False) -> dict:
    """Whitelist + normalise a property insert/patch. Raises ValueError on bad input."""
    out = {k: data[k] for k in PROPERTY_EDITABLE if k in data}

    if "name" in out:
        out["name"] = str(out["name"] or "").strip()
        if not out["name"]:
            raise ValueError("Property name is required.")
    elif not partial:
        raise ValueError("Property name is required.")

    if "status" in out and out["status"] not in PROPERTY_STATUSES:
        raise ValueError(f"status must be one of {', '.join(PROPERTY_STATUSES)}.")

    for key in ("latitude", "longitude"):
        if key in out and out[key] is not None and out[key] != "":
            out[key] = _num(out[key])

    for tkey in ("address", "description"):
        if tkey in out and out[tkey] is not None:
            out[tkey] = str(out[tkey]).strip() or None

    if "guest_emails_enabled" in out:
        v = out["guest_emails_enabled"]
        out["guest_emails_enabled"] = (v if isinstance(v, bool)
                                       else str(v).strip().lower() in ("1", "true", "yes", "on"))

    for ekey, label in (("guest_email_from", "The address emails are sent from"),
                        ("guest_email_reply_to", "The address replies go to")):
        if ekey in out:
            val = str(out[ekey] or "").strip().lower()[:160]
            if val and not EMAIL_RE.match(val):
                raise ValueError(f"{label} is not a valid email address.")
            out[ekey] = val or None

    # A line break is how a header gets smuggled into an email. A sender name
    # never needs one.
    if "guest_email_from_name" in out:
        name = " ".join(str(out["guest_email_from_name"] or "").split())[:80]
        out["guest_email_from_name"] = name or None
    if "guest_contact_phone" in out:
        out["guest_contact_phone"] = " ".join(str(out["guest_contact_phone"] or "").split())[:40] or None
    if "guest_email_logo_url" in out:
        url = str(out["guest_email_logo_url"] or "").strip()[:500]
        # https only: a mail app blocks a plain http image, and anything else in
        # an <img src> is somebody trying something.
        if url and (not url.lower().startswith("https://") or any(c in url for c in ' "<>')):
            raise ValueError("The logo must be a web address starting with https://")
        if url.lower().split("?")[0].endswith(".svg"):
            raise ValueError("Use a PNG or JPG logo. Most email apps cannot show an SVG.")
        out["guest_email_logo_url"] = url or None
    if "guest_payment_instructions" in out:
        out["guest_payment_instructions"] = (str(out["guest_payment_instructions"] or "")
                                             .strip()[:1500] or None)

    return out


def _clean_unit(data: dict, partial: bool = False) -> dict:
    """
    Whitelist + normalise a unit insert/patch — the single-source-of-truth edit
    point. amenities/photos are stored as JSON arrays; bed/bath/guest counts and
    the base rate are validated non-negative. Raises ValueError on bad input.
    """
    out = {k: data[k] for k in UNIT_EDITABLE if k in data}

    if "unit_name" in out:
        out["unit_name"] = str(out["unit_name"] or "").strip()
        if not out["unit_name"]:
            raise ValueError("Unit name is required.")
    elif not partial:
        raise ValueError("Unit name is required.")

    for key in ("bedrooms", "max_guests"):
        if key in out and out[key] is not None:
            val = _int(out[key], None)
            if val is None or val < 0:
                raise ValueError(f"{key} must be a whole number of zero or more.")
            out[key] = val
    if "max_guests" in out and out["max_guests"] is not None and out["max_guests"] < 1:
        raise ValueError("max_guests must be at least 1.")

    for key in ("bathrooms", "base_nightly_rate"):
        if key in out and out[key] is not None:
            val = _num(out[key], None)
            if val is None or val < 0:
                raise ValueError(f"{key} must be a positive number.")
            out[key] = val

    # amenities / photos must be JSON arrays — the canonical lists pushed to
    # every channel. Reject a stray string so a malformed edit can't quietly
    # become the "source of truth".
    for jkey in ("amenities", "photos"):
        if jkey in out and out[jkey] is not None:
            if not isinstance(out[jkey], list):
                raise ValueError(f"{jkey} must be a list.")

    if "currency" in out and out["currency"] is not None:
        out["currency"] = (str(out["currency"]).strip() or "ZMW").upper()

    # Normalise the website handle here as well as in set_unit_slug, so the
    # generic patch route cannot put a space or a slash into a URL.
    if "public_slug" in out:
        raw = out["public_slug"]
        out["public_slug"] = _slugify(raw) or None
        if raw and not out["public_slug"]:
            raise ValueError("A web address needs letters or numbers in it.")

    return out


# ── Property CRUD (tenant-scoped) ────────────────────────────────────────────

def list_properties(db, user_id: str) -> list:
    res = (db.table("properties").select("*")
           .eq("user_id", user_id).order("created_at").execute())
    return getattr(res, "data", None) or []


def get_property(db, user_id: str, property_id: str) -> dict:
    res = (db.table("properties").select("*")
           .eq("id", property_id).eq("user_id", user_id).limit(1).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Property not found.")
    return rows[0]


def create_property(db, user_id: str, data: dict) -> dict:
    row = {"user_id": user_id, **_clean_property(data)}
    res = db.table("properties").insert(row).execute()
    return (getattr(res, "data", None) or [row])[0]


def update_property(db, user_id: str, property_id: str, patch: dict) -> dict:
    clean = _clean_property(patch, partial=True)
    if not clean:
        raise ValueError("Nothing to update.")
    try:
        res = (db.table("properties").update(clean)
               .eq("id", property_id).eq("user_id", user_id).execute())
    except Exception as e:  # noqa: BLE001
        text = str(e)
        if (any(k in clean for k in GUEST_EMAIL_FIELDS)
                and ("PGRST204" in text or "schema cache" in text or _is_missing_column(e))):
            raise SetupRequired(GUEST_EMAILS_SETUP_NEEDED) from e
        raise
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Property not found.")
    return rows[0]


def _void_stays_on_units(db, user_id: str, unit_ids: list, reason: str) -> None:
    """Deleting a unit cascades its bookings away (0015 FK), and the Sale each
    confirmed stay posted stayed in the P&L with nothing left to cancel it by.
    Take that revenue out of the books BEFORE the rows disappear."""
    if not unit_ids:
        return
    try:
        res = (db.table("bookings").select("id,linked_event_id")
               .eq("user_id", user_id).in_("unit_id", list(unit_ids)).execute())
        for b in getattr(res, "data", None) or []:
            _void_event(db, user_id, b.get("linked_event_id"), reason)
            for p in _booking_payments(db, user_id, b["id"]):
                _void_event(db, user_id, p["id"], reason)
    except Exception as exc:  # noqa: BLE001 — never block a delete on the bridge
        log.error("[hospitality] could not unwind stays before delete: %s", exc)


def delete_property(db, user_id: str, property_id: str) -> None:
    """Hard delete. Units cascade (FK on delete cascade); expenses keep the row
    with property_id → null so historical costs already in the books survive."""
    units = [u["id"] for u in list_units(db, user_id, property_id)]
    _void_stays_on_units(db, user_id, units, "Property deleted")
    db.table("properties").delete().eq("id", property_id).eq("user_id", user_id).execute()


# ── Unit CRUD (tenant-scoped) ────────────────────────────────────────────────

def list_units(db, user_id: str, property_id: str | None = None) -> list:
    q = db.table("units").select("*").eq("user_id", user_id)
    if property_id:
        q = q.eq("property_id", property_id)
    res = q.order("created_at").execute()
    return getattr(res, "data", None) or []


def get_unit(db, user_id: str, unit_id: str) -> dict:
    res = (db.table("units").select("*")
           .eq("id", unit_id).eq("user_id", user_id).limit(1).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Unit not found.")
    return rows[0]


def create_unit(db, user_id: str, property_id: str, data: dict) -> dict:
    if not property_id:
        raise ValueError("A unit must belong to a property.")
    # Prove the parent property is this tenant's before attaching (RLS also guards,
    # but a clear 404 beats a foreign-key error the owner can't read).
    get_property(db, user_id, property_id)
    row = {"user_id": user_id, "property_id": property_id, **_clean_unit(data)}
    res = db.table("units").insert(row).execute()
    return (getattr(res, "data", None) or [row])[0]


def update_unit(db, user_id: str, unit_id: str, patch: dict) -> dict:
    """The single-source-of-truth edit point — amenities/rate/bed-bath change here
    once and (in a later phase) propagate to the iCal feed every channel pulls."""
    clean = _clean_unit(patch, partial=True)
    if not clean:
        raise ValueError("Nothing to update.")
    res = (db.table("units").update(clean)
           .eq("id", unit_id).eq("user_id", user_id).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Unit not found.")
    return rows[0]


def delete_unit(db, user_id: str, unit_id: str) -> None:
    """Hard delete the unit. Bookings/channels cascade per the 0015 FKs."""
    _void_stays_on_units(db, user_id, [unit_id], "Unit deleted")
    db.table("units").delete().eq("id", unit_id).eq("user_id", user_id).execute()


# ── Record bridge → the event spine (RFC-001) ────────────────────────────────
# Money never gets wired into engine.py here. A confirmed booking posts a Sale and
# an expense posts an Expense through nervous_system.ingest — the SAME pipeline
# payroll (0014) and the Scheduler (0012) use — so occupancy revenue and property
# costs flow into the existing P&L / cashflow / anomaly reports for free.
# linked_event_id on the row is the bridge back.

def _post_event(db, user_id: str, event_type: str, payload: dict, note: str,
                occurred_at: str | None = None) -> str | None:
    """
    Publish one confirmed Business Event and return its id (to store as
    linked_event_id). source='api' + confidence 1.0 clears the auto-confirm gate,
    so the twin rebuilds and the figure counts immediately. A spine failure must
    not lose the operational row, so we log and return None rather than raise.
    """
    try:
        ev = nervous.EventIn(
            event_type=event_type, payload=payload, source="api",
            confidence=1.0, status="confirmed", note=note, occurred_at=occurred_at,
        )
        saved = nervous.ingest(db, user_id, ev)
        return (saved or {}).get("id")
    except Exception as exc:  # noqa: BLE001 — never let bookkeeping break the booking
        log.error("[hospitality] spine post failed type=%s: %s", event_type, exc)
        return None


def post_missing_booking_sales(db, user_id: str) -> dict:
    """Put the income of every counting stay that never reached the books there.

    A confirmed or completed booking posts its Sale when it is saved. Until the
    September 2026 fix that post could fail silently (a caller with no business
    wrote nothing the books could see), and the booking kept no link, so the
    calendar said "posts to your books" over revenue the books did not have: a
    live account showed K4,000 booked this month and K2,000 in the P&L, and two
    July stays were missing entirely.

    For each such stay, a Sale already in the books for it (payload.booking_id)
    is linked rather than posted again; otherwise one is posted, dated when the
    booking was made, exactly as it would have been. Imported channel blocks
    carry no amount and are left alone. Best-effort, never raises."""
    out = {"linked": 0, "posted": 0}
    if db is None or not user_id:
        return out
    try:
        res = (db.table("bookings")
               .select("id,unit_id,status,total_amount,currency,linked_event_id,check_in,check_out,"
                       "guest_id,guest_name,reference,source,created_at,payment_status,deposit_amount,"
                       "payment_method")
               .eq("user_id", user_id).is_("linked_event_id", "null")
               .in_("status", list(STAY_STATUSES)).limit(500).execute())
        missing = [b for b in (getattr(res, "data", None) or []) if _counts_as_income(b)]
    except Exception as exc:  # noqa: BLE001 — pre-0015, or a column not there yet
        log.info("[hospitality] booking income check skipped for %s: %s", user_id, exc)
        return out
    for b in missing:
        try:
            found = (db.table("business_events").select("id").eq("user_id", user_id)
                     .eq("event_type", "Sale").eq("payload->>booking_id", b["id"])
                     .neq("status", "void").limit(1).execute())
            rows = getattr(found, "data", None) or []
            if rows:
                event_id = rows[0]["id"]
                out["linked"] += 1
            else:
                posted_at = b.get("created_at") or b.get("check_in")
                event_id = _post_event(
                    db, user_id, "Sale",
                    _sale_payload(b.get("unit_id"), b, _num(b.get("total_amount"), 0.0),
                                  b.get("currency") or "ZMW", _customer_name(db, user_id, b)),
                    note=(f"Booking {b.get('check_in')}→{b.get('check_out')}: income that had not "
                          "reached the books, posted by repair"),
                    occurred_at=posted_at,
                )
                if not event_id:
                    continue
                out["posted"] += 1
                b["linked_event_id"] = event_id
                # A stay that is over was paid for, as move_booking_income_to_accrual
                # treats every other stay from before payments could be marked.
                if (str(b.get("check_out") or "")[:10] <= date.today().isoformat()
                        and (b.get("payment_status") or "unpaid") in ("unpaid", "partial")):
                    b["payment_status"] = "paid"
                    (db.table("bookings").update({"payment_status": "paid"})
                     .eq("id", b["id"]).eq("user_id", user_id).execute())
                sync_booking_payment(db, user_id, b, paid_at=posted_at)
            (db.table("bookings").update({"linked_event_id": event_id})
             .eq("id", b["id"]).eq("user_id", user_id).execute())
        except Exception as exc:  # noqa: BLE001 — one stay must not stop the rest
            log.warning("[hospitality] could not repair income for booking %s: %s", b.get("id"), exc)
    if out["linked"] or out["posted"]:
        log.warning("[hospitality] %s: booking income repaired %s", user_id, out)
    return out


def _void_event(db, user_id: str, event_id: str | None, reason: str) -> None:
    """Reverse a previously-posted event (cancellation / row delete). Best-effort."""
    if not event_id:
        return
    try:
        nervous.void(db, user_id, event_id, reason)
    except Exception as exc:  # noqa: BLE001
        log.error("[hospitality] spine void failed event=%s: %s", event_id, exc)


def _now_iso() -> str:
    """Now, in UTC, as the database writes it."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _parse_date(v, field: str) -> date:
    try:
        return date.fromisoformat(str(v))
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a date in YYYY-MM-DD form.")


# ── Guest CRM (tenant-scoped) — id_document_number sealed at rest ─────────────

def _clean_guest(data: dict, partial: bool = False) -> dict:
    """Whitelist + normalise a guest insert/patch (excludes id_document_number,
    which is encrypted separately). Raises ValueError on bad input."""
    out = {k: data[k] for k in GUEST_EDITABLE if k in data}

    if "full_name" in out:
        out["full_name"] = str(out["full_name"] or "").strip()
        if not out["full_name"]:
            raise ValueError("Guest name is required.")
    elif not partial:
        raise ValueError("Guest name is required.")

    if out.get("id_document_type") not in (None, "") and out["id_document_type"] not in GUEST_ID_TYPES:
        raise ValueError(f"id_document_type must be one of {', '.join(GUEST_ID_TYPES)}.")

    for tkey in ("email", "phone", "nationality", "notes"):
        if tkey in out and out[tkey] is not None:
            out[tkey] = str(out[tkey]).strip() or None

    if "vip_flag" in out and out["vip_flag"] is not None:
        out["vip_flag"] = bool(out["vip_flag"])

    return out


def _guest_for_read(row: dict, reveal: bool = False) -> dict:
    """
    Strip the sealed ID token from any guest returned to a client. By default the
    raw number never leaves the server — the response carries a boolean + a masked
    tail only. `reveal=True` (owner/admin path) decrypts the true value.
    """
    out = dict(row)
    sealed = out.pop("id_document_number", None)
    out["id_document_on_file"] = bool(sealed)
    out["id_document_masked"] = field_crypto.mask(sealed)
    if reveal and sealed:
        try:
            out["id_document_number"] = field_crypto.decrypt(sealed)
        except Exception as exc:  # noqa: BLE001
            log.error("[hospitality] id decrypt failed guest=%s: %s", row.get("id"), exc)
            out["id_document_number"] = None
    return out


def list_guests(db, user_id: str, search: str | None = None) -> list:
    """Guests, optionally narrowed to those whose name, email or phone contains
    the search. Matched here, not in the query: the search used to be pasted
    into a PostgREST or=() filter, where a comma or bracket is syntax, so
    looking up "Banda, Mary" returned an error instead of Mary."""
    res = db.table("guests").select("*").eq("user_id", user_id).order("full_name").execute()
    rows = getattr(res, "data", None) or []
    needle = str(search or "").strip().lower()
    if needle:
        words = needle.replace(",", " ").split()
        def hit(r):
            hay = " ".join(str(r.get(k) or "") for k in ("full_name", "email", "phone")).lower()
            return needle in hay or all(w in hay for w in words)
        rows = [r for r in rows if hit(r)]
    return [_guest_for_read(r) for r in rows]


def get_guest(db, user_id: str, guest_id: str, reveal: bool = False) -> dict:
    res = (db.table("guests").select("*")
           .eq("id", guest_id).eq("user_id", user_id).limit(1).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Guest not found.")
    return _guest_for_read(rows[0], reveal=reveal)


def create_guest(db, user_id: str, data: dict, guest_id: str | None = None) -> dict:
    """`guest_id` is for our own code only; an id in `data` is never used."""
    row = {"user_id": user_id, **_clean_guest(data), **({"id": guest_id} if guest_id else {})}
    # Seal the ID document before it ever touches a row. If a number was supplied
    # but no key is configured, refuse rather than store plaintext (fail closed).
    idnum = data.get("id_document_number")
    if idnum not in (None, ""):
        row["id_document_number"] = field_crypto.encrypt(idnum)
    res = db.table("guests").insert(row).execute()
    saved = (getattr(res, "data", None) or [row])[0]
    return _guest_for_read(saved)


def update_guest(db, user_id: str, guest_id: str, patch: dict) -> dict:
    clean = _clean_guest(patch, partial=True)
    if "id_document_number" in patch:
        idnum = patch.get("id_document_number")
        clean["id_document_number"] = field_crypto.encrypt(idnum) if idnum not in (None, "") else None
    if not clean:
        raise ValueError("Nothing to update.")
    res = (db.table("guests").update(clean)
           .eq("id", guest_id).eq("user_id", user_id).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Guest not found.")
    return _guest_for_read(rows[0])


def delete_guest(db, user_id: str, guest_id: str) -> None:
    """Hard delete. Bookings keep the row with guest_id → null (0015 FK) so revenue
    history and the linked Sale events survive the CRM record being removed."""
    db.table("guests").delete().eq("id", guest_id).eq("user_id", user_id).execute()


def list_guest_bookings(db, user_id: str, guest_id: str) -> list:
    res = (db.table("bookings").select("*")
           .eq("user_id", user_id).eq("guest_id", guest_id)
           .order("check_in", desc=True).execute())
    return getattr(res, "data", None) or []


def _bump_guest_stay(db, user_id: str, guest_id: str | None) -> None:
    """Increment a guest's stay_count and set the repeat flag when a real stay is
    booked. Best-effort — a CRM stat must never block the reservation itself."""
    if not guest_id:
        return
    try:
        res = (db.table("guests").select("stay_count")
               .eq("id", guest_id).eq("user_id", user_id).limit(1).execute())
        rows = getattr(res, "data", None) or []
        if not rows:
            return
        count = _int(rows[0].get("stay_count"), 0) + 1
        (db.table("guests")
         .update({"stay_count": count, "is_repeat_guest": count > 1})
         .eq("id", guest_id).eq("user_id", user_id).execute())
    except Exception as exc:  # noqa: BLE001
        log.error("[hospitality] guest stay bump failed guest=%s: %s", guest_id, exc)


# ── Booking engine (tenant-scoped) — the P0 core loop ────────────────────────

def _drop_guest_stay(db, user_id: str, guest_id: str | None) -> None:
    """Undo a counted stay when one is cancelled, declined or marked no-show.

    stay_count only ever went up, so cancelling an agreed stay left the guest
    permanently credited with a visit that never happened, and a property could
    hand a VIP badge to somebody who booked twice and came none."""
    if not guest_id:
        return
    try:
        res = (db.table("guests").select("stay_count")
               .eq("id", guest_id).eq("user_id", user_id).limit(1).execute())
        rows = getattr(res, "data", None) or []
        if not rows:
            return
        count = max(0, _int(rows[0].get("stay_count"), 0) - 1)
        (db.table("guests")
         .update({"stay_count": count, "is_repeat_guest": count > 1})
         .eq("id", guest_id).eq("user_id", user_id).execute())
    except Exception as e:  # noqa: BLE001 — a history count is not worth a 500
        log.warning("[hospitality] could not lower stay count for %s: %s", guest_id, e)


def _clean_booking(data: dict, partial: bool = False) -> dict:
    """
    Whitelist + normalise a booking insert/patch. Validates the date window,
    status/payment vocabularies and non-negative money. Does NOT check availability
    (that needs a DB read — see _assert_free). Raises ValueError on bad input.
    """
    out = {k: data[k] for k in BOOKING_EDITABLE if k in data}

    # Dates: both required on create; if either present on a patch, both must parse
    # and check_out must be strictly after check_in (mirrors bookings_dates_chk).
    ci = out.get("check_in")
    co = out.get("check_out")
    if not partial and (ci is None or co is None):
        raise ValueError("check_in and check_out are required.")
    if ci is not None:
        out["check_in"] = _parse_date(ci, "check_in").isoformat()
    if co is not None:
        out["check_out"] = _parse_date(co, "check_out").isoformat()
    if "check_in" in out and "check_out" in out and out["check_out"] <= out["check_in"]:
        raise ValueError("check_out must be after check_in.")

    if "status" in out and out["status"] not in BOOKING_STATUSES:
        raise ValueError(f"status must be one of {', '.join(BOOKING_STATUSES)}.")
    if "payment_status" in out and out["payment_status"] not in PAYMENT_STATUSES:
        raise ValueError(f"payment_status must be one of {', '.join(PAYMENT_STATUSES)}.")

    if "guests_count" in out and out["guests_count"] is not None:
        gc = _int(out["guests_count"], None)
        if gc is None or gc < 1:
            raise ValueError("guests_count must be at least 1.")
        out["guests_count"] = gc

    for key in ("total_amount", "deposit_amount", "kept_amount"):
        if key in out and out[key] is not None:
            val = _num(out[key], None)
            if val is None or val < 0:
                raise ValueError(f"{key} must be a positive number.")
            out[key] = val

    if "currency" in out and out["currency"] is not None:
        out["currency"] = (str(out["currency"]).strip() or "ZMW").upper()

    if "source" in out and out["source"] is not None:
        src = str(out["source"]).strip().lower().replace("-", "_")
        if src not in BOOKING_SOURCES:
            raise ValueError(f"source must be one of {', '.join(BOOKING_SOURCES)}.")
        out["source"] = src

    if "quoted_total" in out and out["quoted_total"] is not None:
        val = _num(out["quoted_total"], None)
        if val is None or val < 0:
            raise ValueError("quoted_total must be a positive number.")
        out["quoted_total"] = val

    if "guest_email" in out and out["guest_email"]:
        out["guest_email"] = str(out["guest_email"]).strip().lower()

    for tkey, cap in _BOOKING_TEXT_CAPS.items():
        if tkey in out and out[tkey] is not None:
            out[tkey] = str(out[tkey]).strip()[:cap] or None

    return out


def _hold_lapsed(booking: dict, now: datetime | None = None) -> bool:
    """Has an unanswered website request held its nights for long enough?

    Anything that is not a waiting website request answers False: an OTA block
    and an owner's own booking both hold their nights until somebody changes
    them.
    """
    if booking.get("status") != "pending" or booking.get("source") != "website":
        return False
    stamp = booking.get("created_at")
    if not stamp:
        # Pre-0029 rows have no source and never reach here; a row with no
        # timestamp at all keeps its hold, because guessing would free a real
        # guest's nights.
        return False
    try:
        made = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return False
    if made.tzinfo is None:
        made = made.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return (now - made).total_seconds() > _hold_hours() * 3600


def _with_hold_flag(rows: list) -> list:
    """Stamp each booking with whether it is still holding its nights.

    The lapse was enforced in the write guard and read back nowhere else, so
    three other surfaces went on treating a request that had stopped holding
    anything as occupied: the owner's calendar, the KPI row above it, and the
    feed served to Booking.com and Airbnb. The nights were free on the website
    and sold-out everywhere the owner looked.

    `holding` is the server's answer to "does this stand in the way of a paying
    guest", so no screen has to re-derive it from a status and get it wrong.
    """
    for b in rows:
        b["holding"] = (b.get("status") in BLOCKING_STATUSES
                        and not _hold_lapsed(b))
    return rows


def _blocking_overlaps(db, user_id: str, unit_id: str, check_in: str, check_out: str,
                       exclude_booking_id: str | None = None) -> list:
    """Bookings that genuinely stand in the way of these nights.

    Half-open overlap, so a same-day changeover does not clash, and lapsed
    website holds are dropped. ONE function so the write guard and every
    availability read can never disagree about whether a night is free, which
    would show a guest a date the booking endpoint then refuses.
    """
    q = (db.table("bookings").select("id,check_in,check_out,status,source,created_at")
         .eq("user_id", user_id).eq("unit_id", unit_id)
         .in_("status", list(BLOCKING_STATUSES))
         .lt("check_in", check_out).gt("check_out", check_in))
    if exclude_booking_id:
        q = q.neq("id", exclude_booking_id)
    # Not .limit(1): a lapsed hold must not hide a real booking behind it.
    rows = getattr(q.limit(200).execute(), "data", None) or []
    return [b for b in rows if not _hold_lapsed(b)]


def _assert_free(db, user_id: str, unit_id: str, check_in: str, check_out: str,
                 exclude_booking_id: str | None = None) -> None:
    """
    Double-booking guard at WRITE time (acceptance criterion). Two stays overlap iff
    existing.check_in < new.check_out AND existing.check_out > new.check_in — the
    half-open interval test, so a same-day checkout/checkin does NOT collide.
    Only blocking statuses count; a cancelled/no-show booking frees its dates.
    """
    blocking = _blocking_overlaps(db, user_id, unit_id, check_in, check_out,
                                  exclude_booking_id)
    if blocking:
        clash = blocking[0]
        raise DatesUnavailable(
            # For the owner, who is entitled to know what it clashed with.
            f"Those dates clash with an existing booking on this unit "
            f"({clash['check_in']} → {clash['check_out']}). Pick different dates.",
            # For anyone else. The old message went out verbatim on the
            # unauthenticated website endpoint, which told a stranger exactly
            # when another guest arrives and leaves.
            public_message="Those dates have just been taken. Please choose different dates.",
            check_in=clash.get("check_in"),
            check_out=clash.get("check_out"),
        )


def _sale_payload(unit_id: str, booking: dict, amount: float, currency: str,
                  customer: str | None = None) -> dict:
    """The Sale event a confirmed booking posts to the spine.

    booking_id and guest_id are carried so revenue in the books can be traced
    back to the stay and the person who took it. Without them the money arrives
    in the P&L as an anonymous accommodation line, and "what did this corporate
    account spend with us" has no answer even though every fact needed to
    answer it exists one table away.

    It posts ON CREDIT: the stay is income the moment it is agreed, and money
    owed until the guest pays (sync_booking_payment). It used to post as cash,
    so a December stay booked in September sat in the bank balance three months
    before the guest paid anything.
    """
    return {
        "amount": amount,
        "currency": currency,
        "payment_method": "credit",
        "customer": customer or _customer_name(None, None, booking),
        "category": "accommodation",
        "unit_id": unit_id,
        "booking_id": booking.get("id"),
        "guest_id": booking.get("guest_id"),
        "reference": booking.get("reference"),
        "booking_source": booking.get("source") or "direct",
        "check_in": booking.get("check_in"),
        "check_out": booking.get("check_out"),
        "source": "hospitality_booking",
    }


# ── What the guest has paid ──────────────────────────────────────────────────
#
# A stay's Sale is money owed. What the guest has actually handed over posts as
# CustomerPayments carrying the booking_id, and follows payment_status: paid is
# the whole amount, a deposit is deposit_amount, unpaid is nothing. A refunded
# stay is not income at all, so its Sale goes too.

def _customer_name(db, user_id: str | None, booking: dict) -> str:
    """Who owes the money, as the debtors list will show it."""
    name = ""
    if db is not None and user_id and booking.get("guest_id"):
        try:
            name = str(get_guest(db, user_id, booking["guest_id"]).get("full_name") or "").strip()
        except Exception:  # noqa: BLE001 — a missing guest still leaves the booking's own name
            name = ""
    name = name or str(booking.get("guest_name") or "").strip()
    if name:
        return name[:120]
    ref = str(booking.get("reference") or "").strip()
    return f"Booking {ref}" if ref else f"Booking {str(booking.get('check_in') or '')[:10]}".strip()


# A stay called off with money kept (upgrade 5): a non-refundable deposit is
# the owner's income. Cancelling used to void the stay's income AND every
# payment on it, so a K500 deposit the owner kept vanished from their cash.
CALLED_OFF = ("cancelled", "no_show")


def _kept(booking: dict) -> float:
    if booking.get("status") not in CALLED_OFF or booking.get("payment_status") == "refunded":
        return 0.0
    return round(max(0.0, _num(booking.get("kept_amount"), 0.0)), 2)


def _counts_as_income(booking: dict) -> bool:
    return ((booking.get("status") in STAY_STATUSES
             and _num(booking.get("total_amount"), 0.0) > 0
             and booking.get("payment_status") != "refunded")
            or _kept(booking) > 0)


def _income_amount(booking: dict) -> float:
    """What the stay earns: the stay's price, or what was kept when it was called off."""
    kept = _kept(booking)
    return kept if kept > 0 else round(_num(booking.get("total_amount"), 0.0), 2)


def _paid_target(booking: dict) -> float:
    """How much of the stay the booking says the guest has paid."""
    if not _counts_as_income(booking):
        return 0.0
    if _kept(booking) > 0:
        return _kept(booking)
    total = _num(booking.get("total_amount"), 0.0)
    status = booking.get("payment_status") or "unpaid"
    if status == "paid":
        return round(total, 2)
    if status == "partial":
        return round(max(0.0, min(_num(booking.get("deposit_amount"), 0.0), total)), 2)
    return 0.0


def _is_credit(sale: dict | None) -> bool:
    return str(((sale or {}).get("payload") or {}).get("payment_method") or "").lower() == "credit"


def _move_sale_to_credit(db, user_id: str, sale: dict, customer: str) -> None:
    """Turn a booking Sale that went straight to cash into money owed, in place.

    Written directly rather than through nervous.correct: this is the system
    changing how a posting is booked, not an owner correcting a fact, and a
    correction teaches Business Memory. The audit trail still says what
    happened. The caller rebuilds the books."""
    payload = {**(sale.get("payload") or {}), "payment_method": "credit", "customer": customer}
    audit = list(sale.get("audit") or []) + [{
        "at": _now_iso(), "actor": "system", "action": "corrected",
        "note": "Booking income moved to money owed until the guest pays",
    }]
    (db.table("business_events").update({"payload": payload, "audit": audit})
     .eq("id", sale["id"]).eq("user_id", user_id).execute())
    sale["payload"], sale["audit"] = payload, audit


def _booking_payments(db, user_id: str, booking_id: str) -> list:
    res = (db.table("business_events").select("id,payload,occurred_at,status")
           .eq("user_id", user_id).eq("event_type", "CustomerPayment")
           .eq("payload->>booking_id", booking_id).neq("status", "void").limit(50).execute())
    return getattr(res, "data", None) or []


def _payment_payload(booking: dict, sale_payload: dict, amount: float) -> dict:
    # How the guest paid, when the booking says (the owner says it when marking
    # the stay paid). Never guessed: a payment that does not say used to go in
    # as cash, so money paid into the bank showed in the cash drawer. It goes
    # to "Not said how" on the Money page instead, where the owner can say.
    method = nervous.twin.method_key(booking.get("payment_method"))
    said = method if nervous.twin.method_bucket(method) != "unsaid" else None
    return {
        "amount": round(amount, 2),
        "currency": sale_payload.get("currency") or booking.get("currency") or "ZMW",
        "customer": sale_payload.get("customer") or _customer_name(None, None, booking),
        **({"payment_method": said} if said else {}),
        "unit_id": booking.get("unit_id"),
        "booking_id": booking.get("id"),
        "guest_id": booking.get("guest_id"),
        "reference": booking.get("reference"),
        "source": "hospitality_booking",
    }


def sync_booking_payment(db, user_id: str, booking: dict, paid_at: str | None = None) -> None:
    """Make what the books hold as paid for a stay match what the booking says.

    More paid than before posts only the difference, so a deposit keeps the day
    it came in. Less, or a different guest, puts the whole figure back in one
    payment dated when the first one was. A Sale that still went to cash is
    moved to money owed first. Best-effort: never costs the booking."""
    bid = booking.get("id")
    if db is None or not bid:
        return
    try:
        sale = None
        if booking.get("linked_event_id"):
            res = (db.table("business_events").select("id,payload,audit,status,occurred_at,business_id")
                   .eq("id", booking["linked_event_id"]).eq("user_id", user_id).limit(1).execute())
            rows = getattr(res, "data", None) or []
            sale = rows[0] if rows and rows[0].get("status") != "void" else None
        moved = False
        if sale and not _is_credit(sale) and _counts_as_income(booking):
            _move_sale_to_credit(db, user_id, sale, _customer_name(db, user_id, booking))
            moved = True
        target = _paid_target(booking) if sale and _is_credit(sale) else 0.0
        sale_payload = (sale or {}).get("payload") or {}

        existing = _booking_payments(db, user_id, bid)
        have = round(sum(_num((e.get("payload") or {}).get("amount"), 0.0) for e in existing), 2)
        # By guest id, not name: Business Memory can alias a name on one posting
        # and not the other, and every edit would then void and repost.
        other_guest = target > 0 and any(
            (e.get("payload") or {}).get("guest_id") != sale_payload.get("guest_id") for e in existing)
        first_paid = min((str(e.get("occurred_at") or "") for e in existing), default="") or None

        posted = False
        if other_guest or have > target + 0.005:
            for e in existing:
                _void_event(db, user_id, e["id"], "Booking payment changed")
            have = 0.0
            paid_at = paid_at or first_paid
        due = round(target - have, 2)
        if due > 0.005:
            posted = bool(_post_event(
                db, user_id, "CustomerPayment", _payment_payload(booking, sale_payload, due),
                note=f"Guest payment for booking {booking.get('check_in')}→{booking.get('check_out')}",
                occurred_at=paid_at,
            ))
        if moved and not posted:
            import digital_twin as twin
            twin.rebuild(db, user_id, sale.get("business_id"))
    except Exception as exc:  # noqa: BLE001 — bookkeeping must never break the booking
        log.error("[hospitality] payment sync failed booking=%s: %s", bid, exc)


def move_booking_income_to_accrual(db, user_id: str) -> dict:
    """Move every booking Sale that went straight to cash onto money owed.

    Stays that have already ended are marked paid, with the payment dated when
    the Sale was, so the bank balance does not move by a ngwee: the owner had no
    way to say a stay was paid, and money for a stay that is over was collected.
    Stays still to come stay unpaid, and their money leaves cash for money owed
    until the owner marks it paid. Runs once per owner from the heal; a Sale
    already on credit is left alone, so a second run changes nothing."""
    out = {"moved": 0, "marked_paid": 0}
    if db is None or not user_id:
        return out
    try:
        res = (db.table("bookings")
               .select("id,unit_id,status,total_amount,deposit_amount,payment_status,payment_method,"
                       "currency,linked_event_id,check_in,check_out,guest_id,guest_name,reference")
               .eq("user_id", user_id).not_.is_("linked_event_id", "null")
               .in_("status", list(STAY_STATUSES)).limit(1000).execute())
        stays = [b for b in (getattr(res, "data", None) or []) if _counts_as_income(b)]
        if not stays:
            return out
        ev_res = (db.table("business_events").select("id,payload,audit,status,occurred_at,business_id")
                  .eq("user_id", user_id).in_("id", [b["linked_event_id"] for b in stays]).execute())
        sales = {e["id"]: e for e in (getattr(ev_res, "data", None) or []) if e.get("status") != "void"}
    except Exception as exc:  # noqa: BLE001 — pre-0015, or a column not there yet
        log.info("[hospitality] accrual move skipped for %s: %s", user_id, exc)
        return out

    today = date.today().isoformat()
    touched: set = set()
    payments: dict = {}
    for b in stays:
        sale = sales.get(b["linked_event_id"])
        if not sale or _is_credit(sale):
            continue
        try:
            _move_sale_to_credit(db, user_id, sale, _customer_name(db, user_id, b))
            out["moved"] += 1
            touched.add(sale.get("business_id"))
            if str(b.get("check_out") or "")[:10] <= today and (b.get("payment_status") or "unpaid") in ("unpaid", "partial"):
                (db.table("bookings").update({"payment_status": "paid"})
                 .eq("id", b["id"]).eq("user_id", user_id).execute())
                b["payment_status"] = "paid"
                out["marked_paid"] += 1
            target = _paid_target(b)
            if target > 0 and not _booking_payments(db, user_id, b["id"]):
                payments.setdefault(sale.get("business_id"), []).append(nervous.EventIn(
                    event_type="CustomerPayment",
                    payload=_payment_payload(b, sale["payload"], target),
                    source="api", confidence=1.0, status="confirmed",
                    note="Guest payment for a stay already in the books",
                    occurred_at=sale.get("occurred_at"),
                ))
        except Exception as exc:  # noqa: BLE001 — one stay must not stop the rest
            log.warning("[hospitality] could not move booking %s to money owed: %s", b.get("id"), exc)

    import digital_twin as twin
    for business_id, evs in payments.items():
        try:
            nervous.ingest_batch(db, user_id, evs, business_id=business_id)
        except Exception as exc:  # noqa: BLE001
            log.error("[hospitality] accrual payments failed for %s: %s", user_id, exc)
    for business_id in touched:
        try:
            twin.rebuild(db, user_id, business_id)
        except Exception as exc:  # noqa: BLE001
            log.error("[hospitality] rebuild after accrual move failed for %s: %s", user_id, exc)
    if out["moved"]:
        log.warning("[hospitality] %s: booking income moved to money owed %s", user_id, out)
    return out


def attach_guests(db, user_id: str, bookings: list) -> list:
    """Put each booking's guest record on the booking.

    Done in Python with one extra query rather than a PostgREST embed, because
    the embed depends on a foreign-key relationship being detected at the API
    layer and fails as an empty column rather than an error when it is not.
    One `in_` over the ids is boring, obvious and testable.

    Every screen that shows a stay needs the person: the calendar rendered every
    booking as an anonymous coloured cell because guest_id was written on create
    and never read back.
    """
    ids = {b.get("guest_id") for b in bookings if b.get("guest_id")}
    by_id = {}
    if ids:
        try:
            res = (db.table("guests").select("*")
                   .eq("user_id", user_id).in_("id", list(ids)).execute())
            for row in (getattr(res, "data", None) or []):
                by_id[row["id"]] = _guest_for_read(row)
        except Exception as e:  # noqa: BLE001 — a nameless booking beats no booking
            log.warning("[hospitality] could not attach guests: %s", e)

    for b in bookings:
        b["guest"] = by_id.get(b.get("guest_id"))
    return bookings


def list_bookings(db, user_id: str, unit_id: str | None = None, status: str | None = None,
                  frm: str | None = None, to: str | None = None,
                  statuses: list | None = None, source: str | None = None,
                  search: str | None = None, order: str = "check_in",
                  limit: int | None = None, with_guest: bool = True,
                  newest_first: bool | None = None) -> list:
    """Bookings for this account, newest filters last so old callers are unchanged.

    `statuses` takes a set where `status` takes one, because the question an
    owner actually asks is "what is confirmed OR pending", which is the same set
    the calendar treats as occupying a unit.
    """
    q = db.table("bookings").select("*").eq("user_id", user_id)
    if unit_id:
        q = q.eq("unit_id", unit_id)
    if status:
        q = q.eq("status", status)
    if statuses:
        wanted = [x for x in statuses if x in BOOKING_STATUSES]
        if not wanted:
            raise ValueError(f"statuses must be from {', '.join(BOOKING_STATUSES)}.")
        q = q.in_("status", wanted)
    if source:
        q = q.eq("source", str(source).strip().lower().replace("-", "_"))
    # Window overlap: a stay is in [frm,to) if it starts before `to` and ends after `frm`.
    if to:
        q = q.lt("check_in", to)
    if frm:
        q = q.gt("check_out", frm)
    if order in ("check_in", "check_out", "created_at"):
        # "When it came in" means the newest first, and so does any list of
        # stays already over. Oldest-first with a limit of 200 showed a property
        # with history its first 200 bookings, never the recent ones.
        desc = (order == "created_at") if newest_first is None else bool(newest_first)
        q = q.order(order, desc=desc)
    if limit:
        q = q.limit(int(limit))
    res = q.execute()
    rows = getattr(res, "data", None) or []

    # Searched here rather than in the query: the terms an owner types are a
    # guest name, a reference or a phone number, and those live across two
    # tables. Filtering after the join keeps one code path for all of them.
    if with_guest:
        rows = attach_guests(db, user_id, rows)
    if search:
        needle = str(search).strip().lower()
        def hit(b):
            g = b.get("guest") or {}
            return any(needle in str(v or "").lower() for v in (
                b.get("reference"), b.get("guest_name"), b.get("guest_email"),
                b.get("guest_phone"), b.get("organisation"),
                g.get("full_name"), g.get("email"), g.get("phone"),
            ))
        rows = [b for b in rows if hit(b)]
    return _with_hold_flag(rows)


def get_booking(db, user_id: str, booking_id: str) -> dict:
    res = (db.table("bookings").select("*")
           .eq("id", booking_id).eq("user_id", user_id).limit(1).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Booking not found.")
    return _with_hold_flag(rows)[0]


# Columns migration 0029 adds. Everything here is DETAIL about a request: losing
# it costs the owner context, and refusing the write costs them the booking.
_M0029_COLUMNS = (
    "reference", "source", "guest_name", "guest_email", "guest_phone",
    "organisation", "purpose", "arrival_time", "payment_method", "guest_notes",
    "quoted_total", "confirmed_at", "declined_at", "cancelled_at", "decline_reason",
)


def _insert_booking(db, row: dict):
    """Write the booking, and write it even if migration 0029 has not been run.

    Code deploys the moment it is pushed; a migration waits for a person to
    paste it into the SQL editor. In that window every one of the columns below
    is unknown to the database, PostgREST answers PGRST204, and a guest on the
    website gets an error for a room that was free.

    A booking is money and a person waiting. So a schema-cache miss drops the
    new columns and writes the booking anyway: the stay, the dates, the guest
    link and the amount all survive, and the detail is kept in source_notes so
    nothing the guest typed is actually lost. It shouts in the log, because this
    is a state somebody needs to fix, not a mode to live in.
    """
    try:
        return db.table("bookings").insert(row).execute()
    except Exception as e:  # noqa: BLE001
        if "pay_token" in row and _no_stay_link_schema(e):
            # Pre-0035 there is nowhere to keep a pay link. Only the link goes:
            # everything the guest typed still has its columns.
            return _insert_booking(db, {k: v for k, v in row.items() if k != "pay_token"})
        text = str(e)
        if not ("PGRST204" in text or "schema cache" in text
                or ("column" in text.lower() and "not" in text.lower())):
            raise
        missing = [k for k in _M0029_COLUMNS if k in row]
        if not missing:
            raise
        log.error(
            "[hospitality] the bookings table is missing %s, so migration 0029 has "
            "not been run. Writing the booking WITHOUT those columns and keeping "
            "the detail in source_notes. Run 0029_booking_engine.sql. (%s)",
            ", ".join(missing), text[:200],
        )
        # A database without 0029 has no 0035 either, so the pay link goes too.
        kept = {k: v for k, v in row.items() if k not in _M0029_COLUMNS and k != "pay_token"}
        carried = "; ".join(f"{k}: {row[k]}" for k in missing if row.get(k))
        if carried:
            kept["source_notes"] = ((kept.get("source_notes") or "") +
                                    chr(10) + "[pending migration 0029] " +
                                    carried).strip()
        return db.table("bookings").insert(kept).execute()


def create_booking(db, user_id: str, data: dict, fixed: dict | None = None) -> dict:
    """`fixed` is for our own code only (the id and pay link of a website
    request). `data` can be a request body, so those are never read from it."""
    unit_id = data.get("unit_id")
    if not unit_id:
        raise ValueError("A booking must name a unit.")
    unit = get_unit(db, user_id, unit_id)  # proves tenant ownership → clean 404
    if data.get("guest_id"):
        get_guest(db, user_id, data["guest_id"])  # ownership check

    clean = _clean_booking(data)
    clean["currency"] = clean.get("currency") or unit.get("currency") or "ZMW"
    status = clean.get("status", "confirmed")

    # Guard the calendar before writing, but only for statuses that occupy the unit.
    if status in BLOCKING_STATUSES:
        _assert_free(db, user_id, unit_id, clean["check_in"], clean["check_out"])

    row = {"user_id": user_id, **clean, **(fixed or {})}
    res = _insert_booking(db, row)
    saved = (getattr(res, "data", None) or [row])[0]

    # Record bridge: a stay with revenue posts a Sale and links back. A stay
    # entered after the fact as COMPLETED earned its money too; only confirmed
    # used to count, so a past stay typed in as completed never reached the P&L.
    amount = _num(saved.get("total_amount"), 0.0)
    if _counts_as_income({**saved, "status": status}):
        event_id = _post_event(
            db, user_id, "Sale",
            _sale_payload(unit_id, saved, amount, saved.get("currency", "ZMW"),
                          _customer_name(db, user_id, saved)),
            note=f"Booking {unit.get('unit_name', unit_id)} {saved.get('check_in')}→{saved.get('check_out')}",
        )
        if event_id:
            upd = (db.table("bookings").update({"linked_event_id": event_id})
                   .eq("id", saved["id"]).eq("user_id", user_id).execute())
            saved = (getattr(upd, "data", None) or [{**saved, "linked_event_id": event_id}])[0]
            sync_booking_payment(db, user_id, {**saved, "status": status})

    if status in STAY_STATUSES:
        _bump_guest_stay(db, user_id, saved.get("guest_id"))
    return saved


def update_booking(db, user_id: str, booking_id: str, patch: dict) -> dict:
    current = get_booking(db, user_id, booking_id)
    clean = _clean_booking(patch, partial=True)
    if not clean:
        raise ValueError("Nothing to update.")

    new_status = clean.get("status", current["status"])
    unit_id = clean.get("unit_id", current["unit_id"])
    check_in = clean.get("check_in", current["check_in"])
    check_out = clean.get("check_out", current["check_out"])

    # Re-guard if the stay still occupies the unit and its footprint moved.
    footprint_changed = any(
        k in clean for k in ("unit_id", "check_in", "check_out")
    ) or (new_status in BLOCKING_STATUSES and current["status"] not in BLOCKING_STATUSES)
    if new_status in BLOCKING_STATUSES and footprint_changed:
        _assert_free(db, user_id, unit_id, check_in, check_out, exclude_booking_id=booking_id)

    res = (db.table("bookings").update(clean)
           .eq("id", booking_id).eq("user_id", user_id).execute())
    rows = getattr(res, "data", None) or []
    saved = rows[0] if rows else {**current, **clean}

    # Keep the guest's history honest as the status crosses the stay boundary.
    #
    # _bump_guest_stay only ever ran in create_booking, so it fired for a stay
    # typed straight in as confirmed and NEVER for the flow this engine exists
    # for: a website request arrives pending, the owner confirms it later, and
    # the guest's stay_count stayed at zero. Every returning guest read as a
    # first-timer, so is_repeat_guest and the VIP badges were permanently false.
    was_stay = current["status"] in STAY_STATUSES
    now_stay = new_status in STAY_STATUSES
    if now_stay and not was_stay:
        _bump_guest_stay(db, user_id, saved.get("guest_id"))
    elif was_stay and not now_stay:
        _drop_guest_stay(db, user_id, saved.get("guest_id"))

    # Keep the books honest as the stay changes.
    #
    # Only the status crossing was handled. Changing the PRICE of a confirmed
    # stay (the owner agreeing a discount, or correcting a typo) left the Sale at
    # the old figure for ever, and so did moving its dates or unit. A stay going
    # back to pending kept its revenue too. The Sale now always describes the
    # stay as it is: unwound when the stay stops counting, reposted when what it
    # says changes.
    was_live = current.get("linked_event_id")
    amount = _income_amount({**saved, "status": new_status})
    counts = _counts_as_income({**saved, "status": new_status})
    def _same(k):
        a, b = current.get(k), saved.get(k)
        if k == "total_amount":
            return abs(_num(a, 0.0) - _num(b, 0.0)) < 0.005
        return str(a or "")[:10 if k in ("check_in", "check_out") else None] ==             str(b or "")[:10 if k in ("check_in", "check_out") else None]
    changed = any(k in clean and not _same(k)
                  for k in ("total_amount", "currency", "unit_id", "check_in", "check_out", "guest_id")) \
        or abs(_income_amount(current) - amount) > 0.005
    if was_live and (not counts or changed):
        refunded = saved.get("payment_status") == "refunded" and new_status in STAY_STATUSES
        _void_event(db, user_id, was_live,
                    reason="Booking refunded" if refunded and not counts
                    else f"Booking {new_status}" if not counts else "Booking changed")
        (db.table("bookings").update({"linked_event_id": None})
         .eq("id", booking_id).eq("user_id", user_id).execute())
        saved["linked_event_id"] = None
        was_live = None
    if counts and not was_live:
        event_id = _post_event(
            db, user_id, "Sale",
            _sale_payload(unit_id, saved, amount, saved.get("currency", "ZMW"),
                          _customer_name(db, user_id, saved)),
            note=f"Booking {new_status} {saved.get('check_in')}→{saved.get('check_out')}",
        )
        if event_id:
            (db.table("bookings").update({"linked_event_id": event_id})
             .eq("id", booking_id).eq("user_id", user_id).execute())
            saved["linked_event_id"] = event_id
    sync_booking_payment(db, user_id, {**saved, "status": new_status})
    return saved


def confirm_booking(db, user_id: str, booking_id: str) -> dict:
    """Say yes to a request. This is what puts the money in the books.

    update_booking already posts the Sale when a booking crosses into
    confirmed, so this only has to name the decision and stamp when it was
    made. It exists as its own function because "confirm" is the single most
    important verb in the module and it had no name: the dashboard could cancel
    a booking and could not accept one.
    """
    current = get_booking(db, user_id, booking_id)
    if current.get("status") == "confirmed":
        return current
    if current.get("status") in ("cancelled", "declined", "no_show"):
        raise ValueError("That booking was already turned down. Make a new one instead.")

    # Check the nights are STILL free, excluding this booking's own hold.
    #
    # update_booking will not do it for us: pending already blocks, so its
    # "did the footprint move" test is false here and the guard is skipped. That
    # is sound only while nothing else can take the nights, and something can.
    # An iCal import deliberately bypasses the write-time guard, because an OTA
    # block is ground truth about a stay that has already been sold. So a
    # request sitting in the queue can have its nights taken by Booking.com, and
    # confirming it would put two parties in one apartment.
    _assert_free(db, user_id, current["unit_id"], current["check_in"],
                 current["check_out"], exclude_booking_id=booking_id)

    return update_booking(db, user_id, booking_id, {
        "status": "confirmed",
        "confirmed_at": _now_iso(),
    })


def decline_booking(db, user_id: str, booking_id: str, reason: str | None = None) -> dict:
    """Say no to a request that was never agreed to.

    Separate from cancel_booking on purpose: this frees the dates and records a
    reason, and it never touches the books, because a declined request never
    put anything in them.
    """
    current = get_booking(db, user_id, booking_id)
    # Only a request can be declined. The old guard named 'confirmed' alone,
    # which let a COMPLETED stay be turned down: the guest had already been and
    # gone, and declining voided the Sale, quietly removing real money that had
    # been earned from the P&L.
    if current.get("status") != "pending":
        raise ValueError(
            "Only a request that is still waiting can be turned down. "
            f"That booking is {current.get('status')}."
        )
    return update_booking(db, user_id, booking_id, {
        "status": "declined",
        "declined_at": _now_iso(),
        "decline_reason": (str(reason).strip()[:500] or None) if reason else None,
    })


def cancel_booking(db, user_id: str, booking_id: str, refund: bool = False) -> dict:
    """Call off a stay that was agreed. Frees the dates and unwinds the linked
    Sale so cancelled revenue leaves the P&L.

    Money already paid is either KEPT (the default: a non-refundable deposit
    stays as income and in cash, as a Sale of the kept amount) or refunded
    (refund=True: it leaves the books). It used to vanish either way.

    Distinct from decline_booking, which turns down a request that was never
    agreed to in the first place."""
    current = get_booking(db, user_id, booking_id)
    paid = _paid_target(current)
    patch = {"status": "cancelled", "cancelled_at": _now_iso()}
    if paid > 0.005:
        if refund:
            patch["payment_status"] = "refunded"
        else:
            patch["kept_amount"] = paid
    try:
        return update_booking(db, user_id, booking_id, patch)
    except Exception as exc:  # noqa: BLE001
        from db import missing_schema
        if "kept_amount" in patch and missing_schema(exc, "kept_amount"):
            raise ValueError(
                "Keeping the money paid on a cancelled stay needs migration 0035. Run "
                "supabase/migrations/0035_booking_payment_links.sql in Supabase, or cancel "
                "with a refund.") from exc
        raise


def availability(db, user_id: str, unit_id: str, frm: str | None = None,
                 to: str | None = None) -> dict:
    """
    Calendar read model: the blocking date ranges for a unit in a window, so the
    frontend can paint occupied cells without re-deriving overlap. Returns the unit
    plus a list of {check_in, check_out, status, booking_id, channel_id}.
    """
    get_unit(db, user_id, unit_id)  # ownership / 404
    q = (db.table("bookings")
         # source and created_at are here for the lapse test, not for display.
         .select("id,check_in,check_out,status,channel_id,guest_id,source,created_at")
         .eq("user_id", user_id).eq("unit_id", unit_id)
         .in_("status", list(BLOCKING_STATUSES)))
    if to:
        q = q.lt("check_in", to)
    if frm:
        q = q.gt("check_out", frm)
    res = q.order("check_in").execute()
    blocks = [
        {"booking_id": r["id"], "check_in": r["check_in"], "check_out": r["check_out"],
         "status": r["status"], "channel_id": r.get("channel_id"), "guest_id": r.get("guest_id")}
        # A lapsed website hold is not in the way any more. Leaving it in here
        # painted a night as taken that the booking endpoint would happily sell,
        # so the owner turned away a walk-in for a room that was free.
        for r in (getattr(res, "data", None) or []) if not _hold_lapsed(r)
    ]
    return {"unit_id": unit_id, "from": frm, "to": to, "blocks": blocks}


# ── Expenses (tenant-scoped) — feeds engine.py via the spine ─────────────────

def _clean_expense(data: dict, partial: bool = False) -> dict:
    out = {k: data[k] for k in EXPENSE_EDITABLE if k in data}

    if "category" in out:
        if out["category"] not in EXPENSE_CATEGORIES:
            raise ValueError(f"category must be one of {', '.join(EXPENSE_CATEGORIES)}.")
    elif not partial:
        out["category"] = "other"

    if "amount" in out:
        val = _num(out["amount"], None)
        if val is None or val < 0:
            raise ValueError("amount must be a positive number.")
        out["amount"] = val
    elif not partial:
        raise ValueError("Expense amount is required.")

    if "date_incurred" in out and out["date_incurred"] is not None:
        out["date_incurred"] = _parse_date(out["date_incurred"], "date_incurred").isoformat()

    if "currency" in out and out["currency"] is not None:
        out["currency"] = (str(out["currency"]).strip() or "ZMW").upper()

    for tkey in ("description", "receipt_url"):
        if tkey in out and out[tkey] is not None:
            out[tkey] = str(out[tkey]).strip() or None

    return out


def list_expenses(db, user_id: str, property_id: str | None = None, unit_id: str | None = None,
                  frm: str | None = None, to: str | None = None, category: str | None = None) -> list:
    q = db.table("hospitality_expenses").select("*").eq("user_id", user_id)
    if property_id:
        q = q.eq("property_id", property_id)
    if unit_id:
        q = q.eq("unit_id", unit_id)
    if category:
        q = q.eq("category", category)
    if frm:
        q = q.gte("date_incurred", frm)
    if to:
        q = q.lte("date_incurred", to)
    res = q.order("date_incurred", desc=True).execute()
    return getattr(res, "data", None) or []


def create_expense(db, user_id: str, data: dict) -> dict:
    if data.get("property_id"):
        get_property(db, user_id, data["property_id"])   # ownership check
    if data.get("unit_id"):
        get_unit(db, user_id, data["unit_id"])           # ownership check

    clean = _clean_expense(data)
    clean["currency"] = clean.get("currency") or "ZMW"
    row = {"user_id": user_id, **clean}
    res = db.table("hospitality_expenses").insert(row).execute()
    saved = (getattr(res, "data", None) or [row])[0]

    # Record bridge: every cost posts an Expense so it lands in P&L / cashflow.
    event_id = _post_event(
        db, user_id, "Expense",
        {"amount": _num(saved.get("amount"), 0.0), "currency": saved.get("currency", "ZMW"),
         "category": saved.get("category", "other"), "property_id": saved.get("property_id"),
         "unit_id": saved.get("unit_id"), "source": "hospitality_expense"},
        note=saved.get("description") or f"{saved.get('category')} expense",
    )
    if event_id:
        upd = (db.table("hospitality_expenses").update({"linked_event_id": event_id})
               .eq("id", saved["id"]).eq("user_id", user_id).execute())
        saved = (getattr(upd, "data", None) or [{**saved, "linked_event_id": event_id}])[0]
    return saved


def update_expense(db, user_id: str, expense_id: str, patch: dict) -> dict:
    clean = _clean_expense(patch, partial=True)
    if not clean:
        raise ValueError("Nothing to update.")
    res = (db.table("hospitality_expenses").update(clean)
           .eq("id", expense_id).eq("user_id", user_id).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Expense not found.")
    saved = rows[0]

    # Correct the linked Expense event so the books track the edit. Only the
    # amount used to follow, so re-filing a cost from "other" to "utilities"
    # changed the expenses screen and never the P&L's categories.
    fields = {k: saved.get(k) for k in ("amount", "category", "currency", "property_id", "unit_id")
              if k in clean}
    if fields and saved.get("linked_event_id"):
        if "amount" in fields:
            fields["amount"] = _num(fields["amount"], 0.0)
        try:
            nervous.correct(db, user_id, saved["linked_event_id"], {"payload": fields})
        except Exception as exc:  # noqa: BLE001
            log.error("[hospitality] expense event correct failed: %s", exc)
    return saved


def delete_expense(db, user_id: str, expense_id: str) -> None:
    """Void the linked Expense event first (so the cost leaves the books), then
    delete the operational row."""
    res = (db.table("hospitality_expenses").select("linked_event_id")
           .eq("id", expense_id).eq("user_id", user_id).limit(1).execute())
    rows = getattr(res, "data", None) or []
    if rows:
        _void_event(db, user_id, rows[0].get("linked_event_id"), reason="Expense deleted")
    db.table("hospitality_expenses").delete().eq("id", expense_id).eq("user_id", user_id).execute()


# ═════════════════════════════════════════════════════════════════════════════
# iCal channel sync (Phase 3) — the interim channel manager.
#
# Full two-way OTA API access is a partner-approval process a 3-unit host can't
# count on, but every OTA supports iCal import/export even for small hosts. So:
#   • EXPORT — AI-BOS publishes one .ics feed per unit (behind an unguessable
#     token) that every OTA imports; a booking taken on ANY channel blocks the
#     dates everywhere. This alone fixes the "conflicting availability" audit
#     finding without any API partnership.
#   • IMPORT — AI-BOS pulls each OTA's feed nightly (or on demand) and writes the
#     blocks back as bookings, so the one calendar screen is the whole truth.
# ═════════════════════════════════════════════════════════════════════════════

# ── Pure iCal codec (RFC 5545, tolerant) — no DB, unit-testable ──────────────

def _ical_dt(value: str) -> str:
    """UTC timestamp in iCal basic form (DTSTAMP), e.g. 20260708T120000Z."""
    return value


def _fold(line: str) -> str:
    """RFC 5545 §3.1: lines >75 octets are folded. Most OTAs tolerate long lines,
    but fold defensively so strict parsers (Google Calendar) don't choke."""
    if len(line) <= 75:
        return line
    out, rest = line[:75], line[75:]
    while rest:
        out += "\r\n " + rest[:74]
        rest = rest[74:]
    return out


def _esc(text: str) -> str:
    """Escape a TEXT value (SUMMARY etc.) per RFC 5545 §3.3.11."""
    return (str(text).replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\n", "\\n"))


def build_ical(calendar_name: str, blocks: list[dict], now: datetime | None = None) -> str:
    """
    Serialise a unit's occupied date ranges to an iCal VCALENDAR.

    Each block: {uid, check_in 'YYYY-MM-DD', check_out 'YYYY-MM-DD', summary?}.
    All-day VEVENTs use DTEND-exclusive semantics, which line up EXACTLY with our
    half-open [check_in, check_out) booking model — check_out is the free day.
    SUMMARY is deliberately opaque ("Reserved"): a public feed leaks no guest PII.
    """
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//AIBOS//Hospitality//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        _fold("X-WR-CALNAME:" + _esc(calendar_name or "AI-BOS")),
    ]
    for b in blocks:
        ci = str(b["check_in"]).replace("-", "")
        co = str(b["check_out"]).replace("-", "")
        uid = b.get("uid") or secrets.token_hex(8)
        lines += [
            "BEGIN:VEVENT",
            _fold("UID:" + uid),
            "DTSTAMP:" + stamp,
            "DTSTART;VALUE=DATE:" + ci,
            "DTEND;VALUE=DATE:" + co,
            _fold("SUMMARY:" + _esc(b.get("summary") or "Reserved")),
            "STATUS:CONFIRMED",
            "TRANSP:OPAQUE",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def _unfold(text: str) -> list[str]:
    """Reverse RFC 5545 line folding: a line beginning with space/tab continues the
    previous one. Tolerates both CRLF and bare LF feeds."""
    raw = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    for ln in raw:
        if ln[:1] in (" ", "\t") and out:
            out[-1] += ln[1:]
        else:
            out.append(ln)
    return out


def _ical_date(value: str) -> str | None:
    """Pull a YYYY-MM-DD date out of a DTSTART/DTEND value, whether it's a bare
    DATE (20260710) or a DATE-TIME (20260710T140000Z). Returns None if unparseable."""
    v = value.strip()
    digits = "".join(ch for ch in v if ch.isdigit())
    if len(digits) < 8:
        return None
    try:
        return date(int(digits[0:4]), int(digits[4:6]), int(digits[6:8])).isoformat()
    except ValueError:
        return None


def parse_ical(text: str) -> list[dict]:
    """
    Extract availability blocks from an OTA feed. Returns a list of
    {uid, check_in, check_out, summary}. Malformed events are skipped, not fatal —
    one bad VEVENT must not sink a whole sync. DTEND is treated as exclusive; when a
    feed omits it, we assume a single-night block (start + 1 day).
    """
    events: list[dict] = []
    cur: dict | None = None
    for line in _unfold(text or ""):
        head = line.strip()
        if head == "BEGIN:VEVENT":
            cur = {}
            continue
        if head == "END:VEVENT":
            if cur is not None:
                ci = cur.get("check_in")
                co = cur.get("check_out")
                if ci and not co:
                    d = date.fromisoformat(ci)
                    co = date.fromordinal(d.toordinal() + 1).isoformat()
                if ci and co and co > ci:
                    events.append({
                        "uid": cur.get("uid") or secrets.token_hex(8),
                        "check_in": ci, "check_out": co,
                        "summary": cur.get("summary") or "",
                    })
            cur = None
            continue
        if cur is None or ":" not in line:
            continue
        prop, _, value = line.partition(":")
        name = prop.split(";")[0].strip().upper()
        if name == "UID":
            cur["uid"] = value.strip()
        elif name == "DTSTART":
            cur["check_in"] = _ical_date(value)
        elif name == "DTEND":
            cur["check_out"] = _ical_date(value)
        elif name == "SUMMARY":
            cur["summary"] = value.strip()
    return events


# ── Channels CRUD (tenant-scoped) ────────────────────────────────────────────

def _gen_export_token() -> str:
    return secrets.token_urlsafe(24)


def _clean_channel(data: dict, partial: bool = False) -> dict:
    out = {k: data[k] for k in CHANNEL_EDITABLE if k in data}
    if "channel_type" in out:
        if out["channel_type"] not in CHANNEL_TYPES:
            raise ValueError(f"channel_type must be one of {', '.join(CHANNEL_TYPES)}.")
    elif not partial:
        out["channel_type"] = "direct"
    for tkey in ("external_listing_id", "ical_import_url"):
        if tkey in out and out[tkey] is not None:
            out[tkey] = str(out[tkey]).strip() or None
    url = out.get("ical_import_url")
    if url and not url.lower().startswith(("https://", "http://")):
        raise ValueError("A calendar link must start with https://")
    return out


def list_channels(db, user_id: str, unit_id: str) -> list:
    get_unit(db, user_id, unit_id)  # ownership / 404
    res = (db.table("channels").select("*")
           .eq("user_id", user_id).eq("unit_id", unit_id).order("created_at").execute())
    return getattr(res, "data", None) or []


def get_channel(db, user_id: str, channel_id: str) -> dict:
    res = (db.table("channels").select("*")
           .eq("id", channel_id).eq("user_id", user_id).limit(1).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Channel not found.")
    return rows[0]


def create_channel(db, user_id: str, unit_id: str, data: dict) -> dict:
    if not unit_id:
        raise ValueError("A channel must belong to a unit.")
    get_unit(db, user_id, unit_id)  # ownership
    clean = _clean_channel(data)
    # Every channel gets an export token so its unit can publish a feed immediately;
    # sync_status starts 'unconfigured' until an import URL is set / a pull succeeds.
    row = {
        "user_id": user_id, "unit_id": unit_id,
        "ical_export_token": _gen_export_token(),
        "sync_status": "unconfigured",
        **clean,
    }
    res = db.table("channels").insert(row).execute()
    return (getattr(res, "data", None) or [row])[0]


def update_channel(db, user_id: str, channel_id: str, patch: dict) -> dict:
    clean = _clean_channel(patch, partial=True)
    if not clean:
        raise ValueError("Nothing to update.")
    res = (db.table("channels").update(clean)
           .eq("id", channel_id).eq("user_id", user_id).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Channel not found.")
    return rows[0]


def delete_channel(db, user_id: str, channel_id: str) -> None:
    """Hard delete the channel. Bookings imported through it keep the row with
    channel_id → null (0015 FK), so the calendar history survives."""
    db.table("channels").delete().eq("id", channel_id).eq("user_id", user_id).execute()


def rotate_export_token(db, user_id: str, channel_id: str) -> dict:
    """Invalidate the public feed URL (e.g. if it leaked) by minting a new token."""
    get_channel(db, user_id, channel_id)
    res = (db.table("channels").update({"ical_export_token": _gen_export_token()})
           .eq("id", channel_id).eq("user_id", user_id).execute())
    return (getattr(res, "data", None) or [{}])[0]


# ── Export: build a unit's public feed ───────────────────────────────────────

def _blocks_for_unit(db, user_id: str, unit_id: str) -> list[dict]:
    """Every occupying booking on a unit, as export blocks. UID = the AI-BOS booking
    id so an OTA re-import is recognised as ours (skipped) rather than duplicated."""
    res = (db.table("bookings")
           .select("id,check_in,check_out,status,source,created_at")
           .eq("user_id", user_id).eq("unit_id", unit_id)
           .in_("status", list(BLOCKING_STATUSES)).order("check_in").execute())
    out = []
    for r in (getattr(res, "data", None) or []):
        # If we will not hold these nights for the person who asked, we must not
        # tell Booking.com they are sold. A lapsed hold exported as "Reserved"
        # closed the night on every channel for ever.
        if _hold_lapsed(r):
            continue
        out.append({
            "uid": f"{r['id']}@{_ICAL_UID_DOMAIN}",
            "check_in": r["check_in"], "check_out": r["check_out"],
            "summary": "Reserved",
        })
    return out


def ical_export_for_unit(db, user_id: str, unit_id: str) -> str:
    """Authenticated export — for the owner to preview/copy a unit's feed."""
    unit = get_unit(db, user_id, unit_id)
    return build_ical(unit.get("unit_name", "Unit"), _blocks_for_unit(db, user_id, unit_id))


def ical_export_by_token(db, token: str) -> str:
    """
    PUBLIC feed served to OTAs — no user auth; the unguessable token IS the
    capability. Uses the service-role db but stays scoped to the token's own
    channel/unit/user, and exposes only dates + "Reserved" (never guest PII).
    """
    if not token:
        raise ValueError("Feed not found.")
    res = (db.table("channels").select("user_id,unit_id")
           .eq("ical_export_token", token).limit(1).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Feed not found.")
    owner, unit_id = rows[0]["user_id"], rows[0]["unit_id"]
    ures = (db.table("units").select("unit_name")
            .eq("id", unit_id).eq("user_id", owner).limit(1).execute())
    urows = getattr(ures, "data", None) or []
    name = urows[0]["unit_name"] if urows else "Unit"
    return build_ical(name, _blocks_for_unit(db, owner, unit_id))


# ── Import: pull an OTA feed into bookings ───────────────────────────────────

ICAL_MAX_BYTES = 5 * 1024 * 1024       # a year of a busy unit is a few KB
ICAL_MAX_REDIRECTS = 3


def _public_address(host: str) -> bool:
    """True only when every address a hostname resolves to is on the public
    internet. The import URL is whatever an owner pastes, and the server fetches
    it: without this it could be pointed at the host's own private network."""
    import ipaddress
    import socket
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified):
            return False
    return True


def _check_feed_url(url: str) -> str:
    from urllib.parse import urlparse
    parts = urlparse(str(url or "").strip())
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ValueError("A calendar link must start with https://")
    if parts.username or parts.password:
        raise ValueError("A calendar link must not contain a username or password.")
    if not _public_address(parts.hostname):
        raise ValueError("That calendar link does not point at a public website.")
    return parts.geturl()


def sync_error_note(exc: Exception) -> str:
    """What went wrong with a calendar sync, in words the owner can act on.

    The raw exception went on screen: "UnsupportedProtocol: Request URL is
    missing an 'http://' or 'https://' protocol." under a unit on a live
    account, for weeks, with nothing saying what to do about it."""
    name = type(exc).__name__
    if isinstance(exc, ValueError):
        return str(exc)                       # our own checks already speak plainly
    if name in ("UnsupportedProtocol", "InvalidURL"):
        return ("That calendar link is not a full web address. Copy the export link again from "
                "Airbnb or Booking.com (it starts with https://) and paste it in.")
    if name == "HTTPStatusError":
        code = getattr(getattr(exc, "response", None), "status_code", None)
        return (f"The calendar link answered with an error{f' ({code})' if code else ''}. "
                "The listing may have been removed or the link changed: copy it again and paste it in.")
    if name in ("ConnectError", "ConnectTimeout", "ReadTimeout", "PoolTimeout", "RemoteProtocolError"):
        return "The calendar site did not answer. Nothing was changed; it is tried again at the next sync."
    return f"The sync could not finish ({name}). Nothing was changed; it is tried again at the next sync."


def _fetch_ical(url: str) -> str:
    """Fetch a remote .ics. Public hosts only, every redirect re-checked, and
    stopped at ICAL_MAX_BYTES: an owner-supplied link that serves an endless
    file must not fill a 512MB server's memory."""
    import httpx
    current = _check_feed_url(url)
    with httpx.Client(timeout=20.0, follow_redirects=False) as client:
        for _ in range(ICAL_MAX_REDIRECTS + 1):
            with client.stream("GET", current,
                               headers={"User-Agent": "AIBOS-Hospitality/1.0"}) as resp:
                if resp.is_redirect:
                    nxt = resp.headers.get("location") or ""
                    current = _check_feed_url(str(resp.url.join(nxt)))
                    continue
                resp.raise_for_status()
                chunks, size = [], 0
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if size > ICAL_MAX_BYTES:
                        raise ValueError("That calendar feed is too large to be a calendar.")
                    chunks.append(chunk)
                return b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
    raise ValueError("That calendar link redirects too many times.")


def _apply_import(db, user_id: str, channel: dict, events: list[dict]) -> dict:
    """
    Reconcile a parsed OTA feed into `bookings` for one channel. Idempotent:
      • an event we ourselves exported (UID @aibos.app) is skipped — no feedback loop.
      • a new external UID inserts a confirmed availability block (no Sale — the OTA
        collected the money; importing is availability truth, not revenue).
      • a known UID with shifted dates is updated in place.
      • a previously-imported block the feed no longer lists is cancelled (the OTA
        freed those dates), but only if it has not ended yet. Airbnb and
        Booking.com drop a stay from the feed once it is over, and reading that
        as "freed" marked every finished stay as called off, which emptied the
        owner's occupancy history one sync at a time.
      • a block left behind when this unit's channel was removed is adopted, not
        imported again. Removing a channel and adding it back used to put every
        reservation on the calendar twice.
    Returns counts for last_sync_note. Never calls the write-time double-booking
    guard: an OTA block is ground truth about a stay that already happened.
    """
    unit_id, channel_id = channel["unit_id"], channel["id"]
    incoming = {e["uid"]: e for e in events
                if not str(e["uid"]).endswith("@" + _ICAL_UID_DOMAIN)}
    skipped = len(events) - len(incoming)

    try:
        existing_res = (db.table("bookings")
                        .select("id,external_uid,check_in,check_out,status,cancelled_at,updated_at")
                        .eq("user_id", user_id).eq("channel_id", channel_id)
                        .not_.is_("external_uid", "null").execute())
    except Exception:  # noqa: BLE001 — an older schema without those two columns
        existing_res = (db.table("bookings").select("id,external_uid,check_in,check_out,status")
                        .eq("user_id", user_id).eq("channel_id", channel_id)
                        .not_.is_("external_uid", "null").execute())
    existing = {r["external_uid"]: r for r in (getattr(existing_res, "data", None) or [])}

    # Orphans: imported onto this unit by a channel that has since been removed
    # (bookings.channel_id is set null when a channel is deleted).
    orphans: dict = {}
    try:
        orphan_res = (db.table("bookings").select("id,external_uid,check_in,check_out,status")
                      .eq("user_id", user_id).eq("unit_id", unit_id).is_("channel_id", "null")
                      .not_.is_("external_uid", "null").execute())
        orphans = {r["external_uid"]: r for r in (getattr(orphan_res, "data", None) or [])}
    except Exception as exc:  # noqa: BLE001 — adoption is a nicety; the sync still runs
        log.info("[hospitality] orphan lookup skipped: %s", exc)

    today = date.today().isoformat()
    imported = updated = cancelled = 0
    for uid, ev in incoming.items():
        prev = existing.get(uid)
        if prev is None and uid in orphans:
            prev = orphans[uid]
            (db.table("bookings").update({"channel_id": channel_id})
             .eq("id", prev["id"]).eq("user_id", user_id).execute())
            existing[uid] = prev
        if prev is None:
            db.table("bookings").insert({
                "user_id": user_id, "unit_id": unit_id, "channel_id": channel_id,
                "check_in": ev["check_in"], "check_out": ev["check_out"],
                "guests_count": 1, "status": "confirmed", "total_amount": 0,
                "payment_status": "paid", "external_uid": uid,
                "source_notes": f"Imported from {channel.get('channel_type', 'OTA')}",
            }).execute()
            imported += 1
        elif prev["check_in"] != ev["check_in"] or prev["check_out"] != ev["check_out"] \
                or prev["status"] not in BLOCKING_STATUSES:
            (db.table("bookings").update({
                "check_in": ev["check_in"], "check_out": ev["check_out"], "status": "confirmed"})
             .eq("id", prev["id"]).eq("user_id", user_id).execute())
            updated += 1

    # Reconcile removals: imported blocks still blocking, no longer in the feed,
    # and not yet over. A stay that has ended leaves the feed because it ended.
    restored = 0
    for uid, prev in existing.items():
        if uid in incoming:
            continue
        check_out = str(prev.get("check_out") or "")[:10]
        if prev["status"] in BLOCKING_STATUSES and check_out > today:
            (db.table("bookings").update({"status": "cancelled"})
             .eq("id", prev["id"]).eq("user_id", user_id).execute())
            cancelled += 1
        elif (prev["status"] == "cancelled" and not prev.get("cancelled_at") and check_out
              and check_out <= today and str(prev.get("updated_at") or "")[:10] >= check_out):
            # Undo the old mistake: the sync (never the owner, whose cancel sets
            # cancelled_at) called this stay off on or after its last night,
            # which is when a feed drops a stay that happened.
            (db.table("bookings").update({"status": "confirmed"})
             .eq("id", prev["id"]).eq("user_id", user_id).execute())
            restored += 1

    return {"imported": imported, "updated": updated,
            "cancelled": cancelled, "skipped_own": skipped, "restored": restored}


def sync_channel(db, user_id: str, channel_id: str) -> dict:
    """
    Pull one channel's OTA feed and reconcile it, then stamp sync_status /
    last_synced_at / last_sync_note. A fetch or parse failure marks the channel
    'error' with the reason rather than raising — one bad channel must not break a
    batch sync, and the owner sees the reason on the Channels screen.
    """
    channel = get_channel(db, user_id, channel_id)
    now = datetime.now(timezone.utc).isoformat()
    url = channel.get("ical_import_url")
    if not url:
        (db.table("channels").update(
            {"sync_status": "unconfigured", "last_synced_at": now,
             "last_sync_note": "No import URL set."})
         .eq("id", channel_id).eq("user_id", user_id).execute())
        return {"ok": False, "status": "unconfigured", "note": "No import URL set."}

    try:
        text = _fetch_ical(url)
        events = parse_ical(text)
        counts = _apply_import(db, user_id, channel, events)
        note = (f"{counts['imported']} added, {counts['updated']} updated, "
                f"{counts['cancelled']} cancelled ({counts['skipped_own']} own skipped)."
                + (f" {counts['restored']} finished stays restored." if counts.get("restored") else ""))
        (db.table("channels").update(
            {"sync_status": "ok", "last_synced_at": now, "last_sync_note": note})
         .eq("id", channel_id).eq("user_id", user_id).execute())
        return {"ok": True, "status": "ok", "note": note, **counts}
    except Exception as exc:  # noqa: BLE001
        log.error("[hospitality] channel sync failed channel=%s: %s: %s",
                  channel_id, type(exc).__name__, exc)
        note = sync_error_note(exc)[:400]
        (db.table("channels").update(
            {"sync_status": "error", "last_synced_at": now, "last_sync_note": note})
         .eq("id", channel_id).eq("user_id", user_id).execute())
        return {"ok": False, "status": "error", "note": note}


def sync_all_channels(db) -> dict:
    """
    Cron entry point (nightly): pull every channel that has an import URL, across
    ALL tenants, using the service-role db. Mirrors notify.dispatch_briefs — the
    caller (main.py) has already checked CRON_SECRET.
    """
    res = (db.table("channels").select("id,user_id")
           .not_.is_("ical_import_url", "null").execute())
    rows = getattr(res, "data", None) or []
    synced = errors = 0
    for r in rows:
        out = sync_channel(db, r["user_id"], r["id"])
        if out.get("ok"):
            synced += 1
        else:
            errors += 1
    return {"channels": len(rows), "synced": synced, "errors": errors}


# ══════════════════════════════════════════════════════════════════════════════
# PUBLIC BOOKING SURFACE — a property's own website, with no login
# ══════════════════════════════════════════════════════════════════════════════
#
# Every route above needs a Supabase session. A public website does not have one
# and never will, which is why dunslimapartments.com could show its rooms and
# then had nowhere to send a booking.
#
# The pattern is the one the public iCal feed already uses: an unguessable token
# IS the capability. The owner mints it, pastes it into the site's environment,
# and revokes it by rotating. Nothing here reads or writes outside the one
# property that token belongs to.
#
# Three things a booking site actually needs, and nothing else:
#   • the units, so it can show rooms and rates
#   • whether some dates are free
#   • somewhere to send a request
#
# A request lands as `pending`, which is already a blocking status in the
# double-booking guard, so it holds the dates on its own. Nobody is told their
# stay is confirmed: the owner confirms in the dashboard, and THAT is what posts
# the Sale through the existing bridge. A stranger on the internet must never be
# able to write revenue into someone's books.


def _slugify(value: str) -> str:
    """A URL handle from a unit name, used as the fallback when none is set."""
    out = "".join(c.lower() if c.isalnum() else "-" for c in str(value or ""))
    while "--" in out:
        out = out.replace("--", "-")
    return out.strip("-")[:60]


SETUP_NEEDED = (
    "The public website surface is not set up on this database yet. "
    "Run migration 0027_hospitality_public_site.sql in Supabase."
)


def _is_missing_column(exc: Exception) -> bool:
    """Does this failure mean the column simply is not there?

    PostgREST answers a query naming an unknown column with 42703 and a message
    saying so. Before this, that came out of the API as a bare 500 and read like
    a broken endpoint. It is not: it is a migration nobody has run, and saying
    which one turns a morning of looking into a paste.
    """
    text = str(exc).lower()
    return ("42703" in text
            or ("column" in text and ("does not exist" in text or "not exist" in text))
            or "public_site_token" in text)


def mint_site_token(db, user_id: str, property_id: str) -> dict:
    """Give a property a public site token, or replace the one it has.

    Rotating is the revoke: the old token stops resolving the moment this
    returns, so a site whose token has leaked is cut off in one click.
    """
    get_property(db, user_id, property_id)          # ownership → clean 404
    token = _gen_export_token()
    try:
        (db.table("properties").update({"public_site_token": token})
         .eq("id", property_id).eq("user_id", user_id).execute())
    except Exception as e:  # noqa: BLE001
        if _is_missing_column(e):
            raise SetupRequired(SETUP_NEEDED) from e
        raise
    return get_property(db, user_id, property_id)


def clear_site_token(db, user_id: str, property_id: str) -> dict:
    """Take the public site offline entirely."""
    get_property(db, user_id, property_id)
    try:
        (db.table("properties").update({"public_site_token": None})
         .eq("id", property_id).eq("user_id", user_id).execute())
    except Exception as e:  # noqa: BLE001
        if _is_missing_column(e):
            raise SetupRequired(SETUP_NEEDED) from e
        raise
    return get_property(db, user_id, property_id)


def set_unit_slug(db, user_id: str, unit_id: str, slug: str) -> dict:
    """The handle the website uses for this unit in a URL.

    Kept apart from unit_name on purpose: a slug appears in links people have
    already shared, so renaming a unit in the dashboard must not silently break
    the public site.
    """
    clean = _slugify(slug)
    if slug and not clean:
        raise ValueError("A web address needs letters or numbers in it.")
    (db.table("units").update({"public_slug": clean or None})
     .eq("id", unit_id).eq("user_id", user_id).execute())
    return get_unit(db, user_id, unit_id)


def _site_for_token(db, token: str) -> dict:
    """Resolve a site token to its property. Raises ValueError when unknown."""
    if not token or len(str(token)) < 16:
        raise ValueError("Unknown site.")
    try:
        res = (db.table("properties").select("id,user_id,name,status")
               .eq("public_site_token", str(token)).limit(1).execute())
    except Exception as e:  # noqa: BLE001
        if _is_missing_column(e):
            raise SetupRequired(SETUP_NEEDED) from e
        raise
    rows = getattr(res, "data", None) or []
    if not rows:
        raise ValueError("Unknown site.")
    prop = rows[0]
    if prop.get("status") == "inactive":
        raise ValueError("This property is not taking bookings.")
    return prop


def _public_unit(row: dict) -> dict:
    """What a website may see: room facts and the rate. No ids, no guests,
    nothing internal."""
    return {
        "slug": row.get("public_slug") or _slugify(row.get("unit_name")),
        "name": row.get("unit_name"),
        "bedrooms": row.get("bedrooms"),
        "bathrooms": row.get("bathrooms"),
        "max_guests": row.get("max_guests"),
        "amenities": row.get("amenities") or [],
        "photos": row.get("photos") or [],
        "nightly_rate": _num(row.get("base_nightly_rate"), 0.0),
        "currency": row.get("currency") or "ZMW",
    }


def public_units(db, token: str) -> dict:
    prop = _site_for_token(db, token)
    res = (db.table("units").select("*")
           .eq("user_id", prop["user_id"]).eq("property_id", prop["id"])
           .order("unit_name").execute())
    rows = getattr(res, "data", None) or []
    return {"property": prop.get("name"), "units": [_public_unit(r) for r in rows]}


def _unit_by_slug(db, prop: dict, slug: str) -> dict:
    """Find a unit by its public slug, falling back to one derived from the name
    so a property works before anybody has set slugs by hand."""
    slug = str(slug or "").strip().lower()
    if not slug:
        raise ValueError("Which residence?")
    res = (db.table("units").select("*")
           .eq("user_id", prop["user_id"]).eq("property_id", prop["id"]).execute())
    rows = getattr(res, "data", None) or []
    for r in rows:
        if str(r.get("public_slug") or "").strip().lower() == slug:
            return r
    for r in rows:
        if _slugify(r.get("unit_name")) == slug:
            return r
    raise ValueError("That residence does not exist.")


def public_availability(db, token: str, unit_slug: str, frm: str, to: str) -> dict:
    """Are these dates free?

    Half-open [check_in, check_out), so a departure and an arrival on the same
    day do not clash. It is the same rule the write-time guard uses: two
    different answers to one question would be worse than either answer.
    """
    prop = _site_for_token(db, token)
    unit = _unit_by_slug(db, prop, unit_slug)

    check_in = _parse_date(frm, "from")
    check_out = _parse_date(to, "to")
    if check_out <= check_in:
        raise ValueError("Departure must be after arrival.")

    # The same rule the write guard uses, so a night this says is free is a
    # night the booking endpoint will actually accept.
    taken = bool(_blocking_overlaps(db, prop["user_id"], unit["id"],
                                    check_in.isoformat(), check_out.isoformat()))
    return {
        "available": not taken,
        "unit": _public_unit(unit),
        "nights": (check_out - check_in).days,
        "reason": "Those dates are already taken." if taken else "",
    }


# Length caps on everything a stranger can type. Long enough for a real answer,
# short enough that nobody can post a novel into the owner's dashboard.
_PUBLIC_LIMITS = {
    "firstName": 80, "lastName": 80, "email": 160, "phone": 40,
    "organisation": 120, "purpose": 40, "arrivalTime": 40,
    "notes": 1000, "reference": 40, "payment": 40,
}


def _norm_choice(value: str) -> str:
    """Lower-case, underscore-joined. Never rejects: a website adding a new
    dropdown option must not cost somebody a real booking."""
    return "_".join(str(value or "").strip().lower().replace("-", " ").split())


def _capped(data: dict, key: str) -> str:
    return str(data.get(key) or "").strip()[:_PUBLIC_LIMITS.get(key, 200)]


def _max_site_discount() -> float:
    """The deepest discount a property's website may show below the unit's own
    nightly rate before the quote is not believed. Sites give long-stay bands
    (Dunslim: 10% from six nights, 15% from fifteen), so the default leaves room."""
    import os
    try:
        return min(0.9, max(0.0, float(os.environ.get("PUBLIC_SITE_MAX_DISCOUNT") or 0.4)))
    except (TypeError, ValueError):
        return 0.4


def _checked_total(unit: dict, nights: int, quoted: float) -> tuple[float, str]:
    """What a website booking request will actually be charged, and why.

    The total used to be taken straight from the request body. The endpoint is
    public, so anyone could post a week in the best apartment at K1, and a busy
    owner pressing Confirm put K1 in the books and in the guest's confirmation
    email. The unit's rate is the reference: a quote at or above the deepest
    allowed discount stands (so real long-stay prices pass untouched); anything
    lower is charged at the listed rate and the booking says what happened.
    """
    rate = _num(unit.get("base_nightly_rate"), 0.0)
    listed = round(rate * max(nights, 0), 2)
    if listed <= 0:
        return quoted, ("" if quoted <= 0 else
                        "No nightly rate is set for this unit, so the website's price "
                        "could not be checked.")
    if quoted <= 0:
        return listed, "The website sent no price, so the unit's nightly rate was used."
    floor = listed * (1 - _max_site_discount())
    if quoted + 0.5 < floor:
        return listed, (f"CHECK THE PRICE: the website asked for {quoted:,.2f} but "
                        f"{nights} night(s) at the unit's rate is {listed:,.2f}. "
                        "The rate was used.")
    return quoted, ""


# ── The same send, received twice ────────────────────────────────────────────
# Chrome and Edge send a POST again by themselves when a connection they have
# already used drops before any answer arrives (proved with a bare page, 2 Jan
# 2027). The second copy met the dates its own first copy was holding, so the
# guest read "those dates have just been taken" while we held them for them.
# The website makes one reference per send and both copies carry it.

def _send_id(kind: str, *parts) -> str:
    """One id per send, worked out from the send itself. Two copies arriving
    together both find the dates free; they also ask for the same row, and the
    primary key lets only one of them have it. Nothing to migrate."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "\n".join(["aibos-website-request", kind, *map(str, parts)])))


def _is_duplicate(exc: Exception) -> bool:
    text = str(exc)
    return "23505" in text or "duplicate key" in text


def _same_request(db, owner: str, unit_id: str, check_in: str, check_out: str,
                  reference: str, email: str) -> dict | None:
    """The booking this very request already made, if it made one. Every detail
    must match, because the answer carries that booking's pay link."""
    if not reference or not email:
        return None
    try:
        res = (db.table("bookings").select("*")
               .eq("user_id", owner).eq("unit_id", unit_id).eq("source", "website")
               .eq("check_in", check_in).eq("check_out", check_out)
               .eq("reference", reference).eq("guest_email", email)
               .order("created_at", desc=True).limit(1).execute())
        rows = getattr(res, "data", None) or []
    except Exception as e:  # noqa: BLE001 (the date check still stands in the way)
        log.warning("[hospitality] public request: repeat check skipped: %s", e)
        return None
    return rows[0] if rows else None


def _request_result(owner: str, unit: dict, booking: dict, reference: str,
                    check_in: str, check_out: str, repeat: bool = False) -> dict:
    return {
        # Stripped off by the route before it answers the website: the owner's
        # id and the full row are ours, not the internet's. They are here so the
        # alert knows who to tell and what to say.
        "owner_id": owner,
        "booking": booking,
        # A repeat has been announced already. The route tells nobody again.
        "repeat": repeat,
        "reference": reference,
        "booking_id": booking.get("id"),
        "status": booking.get("status") or "pending",
        "unit": unit.get("unit_name"),
        "check_in": check_in,
        "check_out": check_out,
        # The website shows "Pay now" with it. It addresses this booking only.
        "pay_token": booking.get("pay_token"),
    }


def public_booking_request(db, token: str, data: dict) -> dict:
    """Take a booking request from a website. Creates a `pending` booking, or
    answers with the one this same request already made."""
    prop = _site_for_token(db, token)
    owner = prop["user_id"]
    unit = _unit_by_slug(db, prop, data.get("slug") or data.get("unit_slug"))

    check_in = _parse_date(data.get("from"), "from")
    check_out = _parse_date(data.get("to"), "to")
    if check_out <= check_in:
        raise ValueError("Departure must be after arrival.")
    if (check_out - check_in).days > 365:
        raise ValueError("That stay is longer than a year.")

    first, last = _capped(data, "firstName"), _capped(data, "lastName")
    full_name = " ".join(p for p in (first, last) if p) or "Website guest"
    email = _capped(data, "email").lower()
    if "@" not in email:
        raise ValueError("A valid email address is required.")

    guests = _int(data.get("guests"), 1) or 1
    max_guests = _int(unit.get("max_guests"), 0) or 0
    if guests < 1:
        raise ValueError("At least one guest.")
    if max_guests and guests > max_guests:
        raise ValueError(f"{unit.get('unit_name')} sleeps {max_guests}.")

    phone = _capped(data, "phone")

    reference = _capped(data, "reference")
    send = (owner, unit["id"], check_in.isoformat(), check_out.isoformat(), reference, email)

    def already_made() -> dict | None:
        made = _same_request(db, *send)
        return made and _request_result(owner, unit, made, reference, send[2], send[3], repeat=True)

    again = already_made()
    if again:
        return again

    # Reuse the guest record when this person has stayed before, so the CRM does
    # not grow a duplicate for every request from the same address — and keep it
    # CURRENT. Matching on email used to skip the write entirely, so a returning
    # guest with a new phone number or a newly given company had that detail
    # thrown away silently, which is the opposite of what a CRM is for.
    guest_id = None
    try:
        found = (db.table("guests").select("id,full_name,phone")
                 .eq("user_id", owner).eq("email", email).limit(1).execute())
        rows = getattr(found, "data", None) or []
        if rows:
            # Linked, but NOT written to.
            #
            # Filling in blanks here looked like keeping the CRM current, and it
            # meant anyone who knows a past guest's email address could put a
            # phone number onto that guest's record from an anonymous form. The
            # booking carries its own guest_name, guest_email and guest_phone
            # exactly so the snapshot does not need to touch the profile: the
            # owner can see what was typed this time, next to what they already
            # had, and decide which is true.
            guest_id = rows[0]["id"]
        else:
            wanted = _send_id("guest", *send) if reference else None
            try:
                guest_id = create_guest(db, owner, {
                    "full_name": full_name, "email": email, "phone": phone,
                    "notes": "Added from the website booking form.",
                }, wanted).get("id")
            except Exception as e:  # noqa: BLE001
                if not (wanted and _is_duplicate(e)):
                    raise
                guest_id = wanted    # the other copy of this send has just added them
    except Exception as e:  # noqa: BLE001 — a request is worth more than a CRM row
        log.warning("[hospitality] public request: guest record failed: %s", e)

    quoted = max(_num(data.get("totalZmw"), 0.0), 0.0)
    total, price_note = _checked_total(unit, (check_out - check_in).days, quoted)

    details = {
        "unit_id": unit["id"],
        "guest_id": guest_id,
        "check_in": check_in.isoformat(),
        "check_out": check_out.isoformat(),
        "guests_count": guests,
        # quoted_total is what the guest was SHOWN and never moves. total_amount
        # is what will be charged: the quote when it is believable, otherwise
        # the room's own rate, with a note saying so (see _checked_total).
        "total_amount": total,
        "quoted_total": quoted,
        "currency": unit.get("currency") or "ZMW",
        "status": "pending",
        # Every one of these used to be a clause in an English sentence written
        # to source_notes, which nothing in the product ever read back.
        "source": "website",
        "reference": reference,
        "guest_name": full_name,
        "guest_email": email,
        "guest_phone": phone,
        "organisation": _capped(data, "organisation"),
        "purpose": _norm_choice(_capped(data, "purpose")),
        "arrival_time": _capped(data, "arrivalTime"),
        "payment_method": _norm_choice(_capped(data, "payment")),
        "guest_notes": _capped(data, "notes"),
        # source_notes goes back to being what its name says: where this came
        # from. The guest's own words live in guest_notes now, so a plain
        # "show the notes" screen no longer mixes two unrelated things.
        "source_notes": "Booking request from the property website."
                        + (f" {price_note}" if price_note else ""),
    }
    # The link the guest pays on, made with the request. Paying the full price
    # through it confirms the booking (record_link_payment), so a guest who
    # pays is not left waiting on a person to say yes. Saved in the same write
    # as the booking, so a second copy of the request can never read the
    # booking without it. Pre-0035 there is nowhere to keep it and the request
    # goes on without one (_insert_booking).
    fixed = {"pay_token": secrets.token_urlsafe(32)}
    if reference:
        fixed["id"] = _send_id("booking", *send)
    try:
        booking = create_booking(db, owner, details, fixed)
    except Exception as e:  # noqa: BLE001
        taken = isinstance(e, DatesUnavailable)
        if not reference or not (taken or _is_duplicate(e)):
            raise
        # Two copies at once: the other one was saved after we looked.
        again = already_made()
        if again:
            return again
        if taken:
            raise
        # The id belongs to a booking that no longer matches: the owner has
        # moved it since. These dates are free, so this is a request of its own.
        fixed.pop("id")
        booking = create_booking(db, owner, details, fixed)
    return _request_result(owner, unit, booking, reference, send[2], send[3])


# ── Payment links for stays (migration 0035) ─────────────────────────────────
# The owner makes a link for a confirmed stay, for everything still owed or a
# deposit; the guest pays it by mobile money from their phone. A payment that
# arrives goes through update_booking like the owner's own "Deposit paid" and
# "Paid in full" buttons, so sync_booking_payment posts it to the books once.

class StayLinksNotSetUp(ValueError):
    """Migration 0035 is not on this database yet."""


def _no_stay_link_schema(exc: Exception) -> bool:
    from db import missing_schema
    return missing_schema(exc, "pay_token") or missing_schema(exc, "pay_request") \
        or missing_schema(exc, "booking_payments")


_SETUP_NOTE = ("Payment links for stays need migration 0035. Run "
               "supabase/migrations/0035_booking_payment_links.sql in the Supabase SQL editor.")


class PaidShort(ValueError):
    """A guest paid less than the full price of a booking request, so it was
    not confirmed. The caller tells the owner; nothing is in the books."""

    def __init__(self, due: float, paid: float):
        super().__init__(f"paid {paid:,.2f} of {due:,.2f}")
        self.due = due
        self.paid = paid


def awaiting_payment(booking: dict) -> bool:
    """A website request the guest can pay for now. Paying its full price
    confirms it. Not yet income: owed_on stays 0 until it is confirmed."""
    return (booking.get("status") == "pending" and booking.get("source") == "website"
            and _num(booking.get("total_amount"), 0.0) > 0)


def check_bookable(db, booking: dict) -> None:
    """Before a guest pays for a request: are its nights still free? A hold
    can lapse, and an OTA import can take nights a request was holding.
    Raises DatesUnavailable (its public_message is what the guest may read)."""
    if not awaiting_payment(booking):
        return
    _assert_free(db, booking["user_id"], booking["unit_id"],
                 str(booking.get("check_in"))[:10], str(booking.get("check_out"))[:10],
                 exclude_booking_id=booking.get("id"))


def owed_on(booking: dict) -> float:
    """What the guest still owes on a stay that counts as income."""
    if not _counts_as_income(booking):
        return 0.0
    return round(max(0.0, _income_amount(booking) - _paid_target(booking)), 2)


def amount_due(booking: dict) -> float:
    """What the link asks for now: its requested amount, never more than is
    owed. A website request waiting to be paid for asks for its full price."""
    if awaiting_payment(booking):
        return round(_num(booking.get("total_amount"), 0.0), 2)
    owed = owed_on(booking)
    asked = _num(booking.get("pay_request"), 0.0)
    return round(min(asked, owed), 2) if asked > 0 else owed


def ensure_pay_link(db, user_id: str, booking_id: str, amount=None) -> dict:
    """Make (or re-aim) the payment link for a stay. `amount` None or 0 asks for
    everything still owed; a number asks for that much (a deposit)."""
    booking = get_booking(db, user_id, booking_id)
    if not _counts_as_income(booking):
        raise ValueError("Only a confirmed stay with an amount can take a payment. Confirm it first.")
    owed = owed_on(booking)
    if owed <= 0.005:
        raise ValueError("Nothing is owed on this stay: it is paid in full.")
    request = None
    if amount not in (None, "", 0, "0"):
        request = round(_num(amount, -1.0), 2)
        if request <= 0 or request > owed + 0.005:
            raise ValueError(f"Ask for an amount between 1 and {owed:,.2f}, what is still owed.")
    token = booking.get("pay_token") or secrets.token_urlsafe(32)
    try:
        (db.table("bookings").update({"pay_token": token, "pay_request": request})
         .eq("id", booking_id).eq("user_id", user_id).execute())
    except Exception as exc:  # noqa: BLE001
        if _no_stay_link_schema(exc):
            raise StayLinksNotSetUp(_SETUP_NOTE) from exc
        raise
    return {"token": token, "owed": owed, "requested": request if request is not None else owed}


def get_by_pay_token(db, token: str) -> dict | None:
    if not token or len(token) < 20:
        return None
    try:
        res = db.table("bookings").select("*").eq("pay_token", token).limit(1).execute()
    except Exception as exc:  # noqa: BLE001
        if _no_stay_link_schema(exc):
            raise StayLinksNotSetUp(_SETUP_NOTE) from exc
        raise
    rows = getattr(res, "data", None) or []
    return rows[0] if rows else None


def public_stay_view(booking: dict, unit_name: str | None, business: str | None,
                     logo: str | None) -> dict:
    """What a guest sees on the payment page. Whitelisted: the first name only,
    so a forwarded link does not hand a stranger the guest's full name."""
    full = str(((booking.get("guest") or {}).get("full_name")) or booking.get("guest_name") or "").strip()
    try:
        nights = (date.fromisoformat(str(booking.get("check_out"))[:10])
                  - date.fromisoformat(str(booking.get("check_in"))[:10])).days
    except ValueError:
        nights = None
    awaiting = awaiting_payment(booking)
    owed = round(_num(booking.get("total_amount"), 0.0), 2) if awaiting else owed_on(booking)
    due = amount_due(booking)
    return {
        "business_name": business,
        "business_logo_url": logo,
        "unit": unit_name,
        "reference": booking.get("reference"),
        "guest_first_name": full.split()[0] if full else None,
        "check_in": str(booking.get("check_in") or "")[:10],
        "check_out": str(booking.get("check_out") or "")[:10],
        "nights": nights,
        "currency": booking.get("currency") or "ZMW",
        "total": round(_num(booking.get("total_amount"), 0.0), 2),
        "paid": round(_paid_target(booking), 2),
        "owed": owed,
        "amount_due": due,
        "is_deposit": 0 < due < owed - 0.005,
        "payable": owed > 0.005,
        "paid_in_full": _counts_as_income(booking) and owed <= 0.005,
        # A request not confirmed yet: paying it confirms it.
        "awaiting_confirmation": awaiting,
        "status": booking.get("status"),
    }


def record_link_payment(db, user_id: str, booking_id: str, amount: float,
                        reference: str | None = None, method: str = "mobile_money") -> dict:
    """A guest's link payment arrived: it goes into the books as a
    CustomerPayment (mobile money or card) carrying the provider's reference,
    and the booking follows.

    A website request that is still waiting is CONFIRMED first when the guest
    paid its full price: the dates are checked again, the Sale is posted, and
    then the payment goes against it. A request paid short raises PaidShort and
    one whose nights were taken meanwhile raises DatesUnavailable; neither
    touches the books, and the caller tells the owner.

    Returns {"booking", "applied", "excess", "confirmed"}. Only what the stay still owes is
    applied. The rest (`excess`) is money the guest paid twice, or paid after
    the owner had already recorded the stay as paid: the caller must tell the
    owner, because it is owed back. Before, it was absorbed in silence, and a
    link payment was booked as cash in the drawer when it sat in the business's
    mobile money account.

    Raises ValueError when the stay no longer takes money (cancelled meanwhile),
    so the caller can tell the owner, and RuntimeError when the books could not
    take the payment, so the caller can try again later. Safe to call again
    for the same reference: a payment already in the books is not posted twice."""
    booking = get_booking(db, user_id, booking_id)
    value = round(_num(amount, 0.0), 2)
    method = method if method in PAYMENT_METHODS else "mobile_money"
    confirmed = False
    if awaiting_payment(booking):
        due = amount_due(booking)
        if value < due - 0.005:
            raise PaidShort(due, value)
        booking = confirm_booking(db, user_id, booking_id)
        confirmed = booking.get("status") in STAY_STATUSES
    if not _counts_as_income(booking):
        raise ValueError(f"the stay is {booking.get('status')}")

    total = _num(booking.get("total_amount"), 0.0)
    existing = _booking_payments(db, user_id, booking_id) if reference else []
    already = next((e for e in existing
                    if (e.get("payload") or {}).get("payment_reference") == reference), None)
    saved = booking
    if already is not None:
        # Posted on an earlier attempt that stopped after the post. Whether or
        # not the booking moved on then, the books say what has been paid: the
        # booking is brought to that figure, never to "booking + this payment"
        # a second time.
        applied = round(min(value, _num((already.get("payload") or {}).get("amount"), 0.0)), 2)
        have = round(sum(_num((e.get("payload") or {}).get("amount"), 0.0) for e in existing), 2)
        if abs(have - _paid_target(booking)) > 0.005:
            saved = update_booking(db, user_id, booking_id, _paid_patch(total, have))
    else:
        applied = round(min(value, owed_on(booking)), 2)
        if applied > 0.005:
            if not _post_stay_payment(db, user_id, booking, applied, None, method, reference):
                raise RuntimeError("the payment could not be saved to the books")
            saved = update_booking(db, user_id, booking_id,
                                   _paid_patch(total, _paid_target(booking) + applied))
    excess = round(max(0.0, value - applied), 2)
    # The link has done its job for this amount; the next one asks for the rest.
    try:
        (db.table("bookings").update({"pay_request": None})
         .eq("id", booking_id).eq("user_id", user_id).execute())
    except Exception:  # noqa: BLE001
        pass
    return {"booking": saved, "applied": applied, "excess": excess, "confirmed": confirmed}


# ── Instalments: each payment on a stay with its own date and method ─────────
# (upgrades 4 and 9). A stay could hold one deposit and then "the rest", every
# payment took the one method the guest mentioned when booking, and nothing
# listed what had come in when. Each payment is now its own CustomerPayment in
# the books, with its date and method, and the booking's paid status follows
# the total. Posted first and the booking updated after, so sync_booking_payment
# finds the books already matching and posts nothing twice.

PAYMENT_METHODS = ("cash", "mobile_money", "card", "bank")


def list_booking_payments(db, user_id: str, booking_id: str) -> list:
    get_booking(db, user_id, booking_id)                 # theirs, or ValueError
    rows = _booking_payments(db, user_id, booking_id)
    out = [{
        "id": r.get("id"),
        "date": str(r.get("occurred_at") or "")[:10],
        "amount": round(_num((r.get("payload") or {}).get("amount"), 0.0), 2),
        # As the entry says it, or None: "Not said how" is shown as that.
        "method": (r.get("payload") or {}).get("payment_method") or None,
    } for r in rows]
    out.sort(key=lambda p: (p["date"], p["id"] or ""))
    return out


def _paid_patch(total: float, paid: float) -> dict:
    if paid <= 0.005:
        return {"payment_status": "unpaid", "deposit_amount": None}
    if paid >= total - 0.005:
        return {"payment_status": "paid"}
    return {"payment_status": "partial", "deposit_amount": round(paid, 2)}


def add_booking_payment(db, user_id: str, booking_id: str, amount, paid_on=None,
                        method: str = "cash") -> dict:
    booking = get_booking(db, user_id, booking_id)
    if not _counts_as_income(booking):
        raise ValueError("Only a confirmed stay with an amount can take a payment. Confirm it first.")
    owed = owed_on(booking)
    value = round(_num(amount, -1.0), 2)
    if value <= 0:
        raise ValueError("Enter how much the guest paid.")
    if value > owed + 0.005:
        raise ValueError(f"That is more than the {owed:,.2f} still owed on this stay.")
    method = str(method or "cash").strip().lower()
    if method not in PAYMENT_METHODS:
        raise ValueError("Choose cash, mobile money, card or bank.")
    day = None
    if paid_on:
        try:
            d = date.fromisoformat(str(paid_on)[:10])
        except ValueError:
            raise ValueError("That date is not a real date.") from None
        # The owner's day: Lusaka is two hours ahead of UTC all year, so from
        # midnight to 02:00 a payment taken today was refused as tomorrow's.
        if d > (datetime.now(timezone.utc) + timedelta(hours=2)).date():
            raise ValueError("A payment cannot be dated in the future.")
        day = f"{d.isoformat()}T12:00:00+00:00"

    if not _post_stay_payment(db, user_id, booking, value, day, method):
        raise ValueError("The payment could not be saved to your books. Try again in a moment.")
    total = _num(booking.get("total_amount"), 0.0)
    saved = update_booking(db, user_id, booking_id, _paid_patch(total, _paid_target(booking) + value))
    return {"booking": saved, "payments": list_booking_payments(db, user_id, booking_id)}


def _post_stay_payment(db, user_id: str, booking: dict, value: float, day: str | None,
                       method: str, reference: str | None = None) -> bool:
    """Post one payment on a stay as its own CustomerPayment. True when it is in
    the books. The caller moves the booking on afterwards, so sync_booking_payment
    finds the books already matching and posts nothing twice."""
    # Bring the books in line first (a Sale that still went to cash moves to
    # money owed), then post this payment as its own event.
    sync_booking_payment(db, user_id, booking)
    sale_payload = {}
    if booking.get("linked_event_id"):
        res = (db.table("business_events").select("payload").eq("id", booking["linked_event_id"])
               .eq("user_id", user_id).limit(1).execute())
        rows = getattr(res, "data", None) or []
        sale_payload = (rows[0].get("payload") or {}) if rows else {}
    payload = {**_payment_payload(booking, sale_payload, value), "payment_method": method}
    if reference:
        payload["payment_reference"] = reference
        # Once, however many times the settlement is retried.
        payload["client_ref"] = f"stay-pay:{reference}"[:64]
    return bool(_post_event(db, user_id, "CustomerPayment", payload,
                            note=f"Guest payment for booking {booking.get('check_in')}→{booking.get('check_out')}",
                            occurred_at=day))


def remove_booking_payment(db, user_id: str, booking_id: str, event_id: str) -> dict:
    booking = get_booking(db, user_id, booking_id)
    pay = next((p for p in list_booking_payments(db, user_id, booking_id) if p["id"] == event_id), None)
    if pay is None:
        raise ValueError("That payment is not on this booking.")
    _void_event(db, user_id, event_id, "Payment removed from the booking")
    total = _num(booking.get("total_amount"), 0.0)
    left = max(0.0, _paid_target(booking) - pay["amount"])
    saved = update_booking(db, user_id, booking_id, _paid_patch(total, left))
    return {"booking": saved, "payments": list_booking_payments(db, user_id, booking_id)}
