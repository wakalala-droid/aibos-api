"""
AI-BOS — Digital Twin projector  (Directive Initiative 12, Bible 2nd Law).

The Digital Twin is a DERIVED representation of the current state of the business.
`business_events` is the source of record; the twin is a fold over it. This module:

  • project(events)         — pure function: list of events → state dict.
  • rebuild(user_id, db)    — load confirmed events, project, persist to business_state.

Because project() is pure and rebuild() replays the whole confirmed log, the twin is
always exactly a function of the events (ADR-001 D5). That guarantees idempotency and
gives free rollback: void an event and rebuild, and reality is corrected. For v1 we
rebuild-on-write (O(n) per write) for guaranteed correctness; incremental apply is a
later optimization, not a correctness requirement.

──────────────────────────────────────────────────────────────────────────────
The fold (documented mapping — RFC-001 §5). Money fields are positive magnitudes;
direction is implied by event_type. payment_method == 'credit' routes through
receivables/payables instead of cash.

  event_type           cash            P&L              balances
  ─────────────────────────────────────────────────────────────────────────────
  Sale                 +amount*        +revenue         credit → +receivables
  CustomerPayment      +amount         —                −receivables
  Purchase             −amount*        +costs           credit → +payables
  SupplierPayment      −amount         —                −payables
  Expense / Salary     −amount         +costs           —
  TaxPayment           −amount         +costs           —
  AssetPurchase        −amount         —                +assets_value
  InventoryReceipt     −amount*        —                +inventory_value; credit → +payables
  InventoryAdjustment  —               —                ±inventory_value (delta·unit_cost)
  Loan (received)      +amount         —                +liabilities
  Loan (repayment)     −amount         —                −liabilities
  Refund (to_customer) −amount         −revenue         —
  Refund (from_supplier) +amount       −costs           —
  Transfer             0 (cash-neutral, single pool in v1)

  * cash unaffected when payload.payment_method == 'credit'.
──────────────────────────────────────────────────────────────────────────────
"""

import logging
import math
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

import money

log = logging.getLogger("aibos.twin")

EVENT_TYPES = (
    "Sale", "Purchase", "Expense", "InventoryReceipt", "InventoryAdjustment",
    "Salary", "SupplierPayment", "CustomerPayment", "AssetPurchase",
    "TaxPayment", "Loan", "Refund", "Transfer",
)


def cash_direction(event_type: str, payload: dict | None) -> str:
    """Which way CASH moved for one event: "in", "out", or "" for none.

    The cash column of the fold table above, as one function, so every report
    that talks about "money in" agrees with the cash figure. Two of them kept
    their own lists and counted every Sale as money in. Since bookings post as
    credit sales that are paid later, a K2,000 stay then showed as K4,000 of
    money in: once when booked, again when the guest paid.
    """
    p = payload or {}
    on_credit = str(p.get("payment_method", "")).lower() == "credit"
    direction = str(p.get("direction") or "").lower()
    if event_type == "Sale":
        return "" if on_credit else "in"
    if event_type == "CustomerPayment":
        return "in"
    if event_type in ("Purchase", "InventoryReceipt"):
        return "" if on_credit else "out"
    if event_type in ("SupplierPayment", "Expense", "Salary", "TaxPayment", "AssetPurchase"):
        return "out"
    if event_type == "Loan":
        return "out" if direction == "repayment" else "in"
    if event_type == "Refund":
        return "in" if direction == "from_supplier" else "out"
    return ""


# Where the cash is (upgrade 9). The fold keeps one cash pool; this splits it by
# how each payment was made, so an owner can see the cash drawer, the mobile
# money wallet and the bank apart. Card payments settle into the bank.
#
# Read, never rewritten: an entry keeps the words it was saved with. Spreadsheets
# and the AI say "Airtel Money", "bank transfer" or "POS" as often as "bank", and
# each of those used to land in "Not said how" although it said exactly how.
_METHOD_BUCKET = {
    "cash": "cash", "petty_cash": "cash", "till": "cash", "cash_drawer": "cash",
    "cash_in_hand": "cash",
    "mobile_money": "mobile_money", "momo": "mobile_money", "mobile": "mobile_money",
    "mtn": "mobile_money", "mtn_money": "mobile_money", "mtn_momo": "mobile_money",
    "mtn_mobile_money": "mobile_money", "airtel": "mobile_money", "airtel_money": "mobile_money",
    "zamtel": "mobile_money", "zamtel_kwacha": "mobile_money", "zamtel_money": "mobile_money",
    "wallet": "mobile_money", "e_wallet": "mobile_money", "ewallet": "mobile_money",
    "bank": "bank", "bank_transfer": "bank", "bank_deposit": "bank", "transfer": "bank",
    "eft": "bank", "rtgs": "bank", "swift": "bank", "direct_deposit": "bank",
    "cheque": "bank", "check": "bank", "card": "bank", "debit_card": "bank",
    "credit_card": "bank", "visa": "bank", "mastercard": "bank", "pos": "bank", "swipe": "bank",
}


def method_key(method) -> str:
    """A payment method as one lower-case word: "Airtel Money" is airtel_money."""
    return "_".join(str(method or "").strip().lower().replace("-", " ").split())


def method_bucket(method) -> str:
    """cash | mobile_money | bank | unsaid, from a payload's payment_method."""
    return _METHOD_BUCKET.get(method_key(method), "unsaid")


def cash_by_method(events: list, opening_cash: float = 0.0) -> dict:
    """The cash figure split by where the money sits. Pure.

    Every confirmed event that moves cash (cash_direction) lands in the bucket
    of its payment_method; a Transfer moves money between buckets (payload
    from / to). A record that does not say how it was paid is counted as
    "unsaid" rather than guessed. The buckets plus the opening balance add up
    to exactly the twin's cash: both are added up in whole ngwee, so they
    cannot drift apart by a rounding."""
    out = {"cash": 0, "mobile_money": 0, "bank": 0, "unsaid": 0}
    for ev in events or []:
        if ev.get("status") not in (None, "confirmed"):
            continue
        p = ev.get("payload") or {}
        amount = money.ngwee(p.get("amount"))
        if ev.get("event_type") == "Transfer":
            src, dst = method_bucket(p.get("from")), method_bucket(p.get("to"))
            out[src] -= amount
            out[dst] += amount
            continue
        direction = cash_direction(ev.get("event_type"), p)
        if direction:
            out[method_bucket(p.get("payment_method"))] += amount if direction == "in" else -amount
    opening = money.ngwee(opening_cash)
    result = {k: money.kwacha(v) for k, v in out.items()}
    result["opening"] = money.kwacha(opening)
    result["total"] = money.kwacha(sum(out.values()) + opening)
    return result


def _num(v, default=0.0) -> float:
    # A NaN or infinity already in the log counts as nothing: one of them used
    # to turn every figure it touched into NaN (see nervous_system._non_finite).
    try:
        if v is None:
            return float(default)
        out = float(v)
        return out if math.isfinite(out) else float(default)
    except (TypeError, ValueError):
        return float(default)


# Lusaka is UTC+2 all year. Entries are stored in UTC, so a sale rung up at
# 00:30 on New Year's Day is 22:30 on 31 December there: read as it stands, it
# was counted in December's sales and December's profit (1 January 2027). The
# owner's day is the one that counts, as the money line has always had it.
_LUSAKA = timezone(timedelta(hours=2))


def day_key(occurred_at) -> str:
    """The owner's calendar day for an entry, 'YYYY-MM-DD'; '' when it has none."""
    s = str(occurred_at or "")
    if len(s) < 10 or s[4] != "-":
        return ""
    # Only the last two hours of a UTC day are another day in Lusaka, and a
    # bare date is the day it says.
    utc = s.endswith(("Z", "+00:00", "+00"))
    if len(s) < 16 or (utc and s[11:13] < "22"):
        return s[:10]
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return s[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_LUSAKA).date().isoformat()


def _month_key(occurred_at) -> str:
    """The owner's month for an entry, 'YYYY-MM'. Falls back to 'unknown'."""
    s = str(occurred_at or "")
    return (day_key(s) or s)[:7] if len(s) >= 7 and s[4] == "-" else "unknown"


def _empty_state() -> dict:
    return {
        "currency": "ZMW",
        "opening_cash": 0.0,
        "cash": 0.0,
        "total_revenue": 0.0,
        "total_costs": 0.0,
        "total_profit": 0.0,
        "avg_margin": 0.0,
        "receivables": 0.0,
        "payables": 0.0,
        "inventory_value": 0.0,
        "assets_value": 0.0,
        "liabilities": 0.0,
        "customers": 0,
        "suppliers": 0,
        "employees": 0,
        "health_score": 0,
        "health_label": "No Data",
        "monthly": [],
        "event_count": 0,
        "last_event_id": None,
        "last_event_at": None,
    }


def project(events: list, opening_cash: float = 0.0, currency: str = "ZMW") -> dict:
    """
    Pure fold: confirmed (non-void) events → current state dict.
    `events` should already be filtered to status == 'confirmed' and ordered by
    occurred_at ascending; project() also self-guards by skipping void rows.

    Every figure is added up in whole ngwee (money.py), each amount first
    rounded to the ngwee from its decimal text. A float sum of thousands of
    entries drifts, and so did totals that were each rounded on their own: the
    cash, what is owed, the months and the split by payment method now agree
    with each other exactly, to the last ngwee.
    """
    N = money.ngwee
    s = _empty_state()
    s["currency"] = currency or "ZMW"
    opening = N(opening_cash)
    cash = opening
    t = {"total_revenue": 0, "total_costs": 0, "receivables": 0, "payables": 0,
         "inventory_value": 0, "assets_value": 0, "liabilities": 0}

    monthly = OrderedDict()  # month -> {"revenue": x, "costs": y}, in ngwee
    customers, suppliers, employees = set(), set(), set()

    def bump_month(month, *, revenue=0, costs=0):
        m = monthly.setdefault(month, {"revenue": 0, "costs": 0})
        m["revenue"] += revenue
        m["costs"] += costs

    folded = 0
    last_id = last_at = None

    for ev in events:
        if ev.get("status") == "void":
            continue
        etype = ev.get("event_type")
        if etype not in EVENT_TYPES:
            continue  # unknown type — never fabricate behaviour (SAFEGUARD §0.1)

        p = ev.get("payload") or {}
        amount = N(p.get("amount"))
        on_credit = str(p.get("payment_method", "")).lower() == "credit"
        month = _month_key(ev.get("occurred_at"))
        direction = str(p.get("direction", "")).lower()

        if etype == "Sale":
            t["total_revenue"] += amount
            bump_month(month, revenue=amount)
            if on_credit:
                t["receivables"] += amount
            else:
                cash += amount
            if p.get("customer"):
                customers.add(str(p["customer"]).strip().lower())

        elif etype == "CustomerPayment":
            cash += amount
            t["receivables"] -= amount
            if p.get("customer"):
                customers.add(str(p["customer"]).strip().lower())

        elif etype == "Purchase":
            t["total_costs"] += amount
            bump_month(month, costs=amount)
            if on_credit:
                t["payables"] += amount
            else:
                cash -= amount
            if p.get("supplier"):
                suppliers.add(str(p["supplier"]).strip().lower())

        elif etype == "SupplierPayment":
            cash -= amount
            t["payables"] -= amount
            if p.get("supplier"):
                suppliers.add(str(p["supplier"]).strip().lower())

        elif etype in ("Expense", "Salary"):
            t["total_costs"] += amount
            bump_month(month, costs=amount)
            cash -= amount
            if etype == "Salary" and p.get("employee"):
                employees.add(str(p["employee"]).strip().lower())

        elif etype == "TaxPayment":
            t["total_costs"] += amount
            bump_month(month, costs=amount)
            cash -= amount

        elif etype == "AssetPurchase":
            t["assets_value"] += amount
            cash -= amount

        elif etype == "InventoryReceipt":
            t["inventory_value"] += amount
            # Stock delivered on credit is owed to the supplier, as a credit
            # Purchase is (and as the ledger export already said). It used to
            # owe nobody, so paying that supplier drove payables below zero.
            if on_credit:
                t["payables"] += amount
            else:
                cash -= amount
            if p.get("supplier"):
                suppliers.add(str(p["supplier"]).strip().lower())

        elif etype == "InventoryAdjustment":
            t["inventory_value"] += N(money.dec(p.get("delta_qty")) * money.dec(p.get("unit_cost")))

        elif etype == "Loan":
            if direction == "repayment":
                cash -= amount
                t["liabilities"] -= amount
            else:  # received (default)
                cash += amount
                t["liabilities"] += amount

        elif etype == "Refund":
            if direction == "from_supplier":
                cash += amount
                t["total_costs"] -= amount
                bump_month(month, costs=-amount)
            else:  # to_customer (default)
                cash -= amount
                t["total_revenue"] -= amount
                bump_month(month, revenue=-amount)

        elif etype == "Transfer":
            pass  # cash-neutral in v1 (single cash pool)

        folded += 1
        last_id = ev.get("id", last_id)
        last_at = ev.get("occurred_at", last_at)

    # ── Derive totals ─────────────────────────────────────────────────────────
    K = money.kwacha
    s["opening_cash"] = K(opening)
    s["cash"] = K(cash)
    for key, value in t.items():
        s[key] = K(value)
    s["total_profit"] = K(t["total_revenue"] - t["total_costs"])
    s["avg_margin"] = round(
        ((t["total_revenue"] - t["total_costs"]) / t["total_revenue"] * 100) if t["total_revenue"] > 0 else 0.0, 2
    )

    score = max(0, min(100, int(s["avg_margin"] * 2.5)))  # mirrors engine1 health
    s["health_score"] = score
    if folded == 0:
        s["health_label"] = "No Data"
    elif score >= 75:
        s["health_label"] = "Excellent"
    elif score >= 50:
        s["health_label"] = "Healthy"
    elif score >= 25:
        s["health_label"] = "At Risk"
    else:
        s["health_label"] = "Critical"

    s["customers"] = len(customers)
    s["suppliers"] = len(suppliers)
    s["employees"] = len(employees)

    # Monthly bridge (RFC-001 §7) — ordered, to the ngwee, lowercase keys.
    s["monthly"] = [
        {"month": k, "revenue": K(v["revenue"]), "costs": K(v["costs"])}
        for k, v in sorted(monthly.items())
        if k != "unknown"
    ]
    s["event_count"] = folded
    s["last_event_id"] = last_id
    s["last_event_at"] = last_at
    return s


def monthly_rows_for_engine1(state: dict) -> list:
    """
    Adapt the twin's monthly[] into the exact shape run_engine1() expects:
    [{month, revenue, costs, profit, margin}, ...] (engine.py line ~26-29).
    This is the backward-compat bridge (Roadmap 1.6 / Initiative 9): the existing
    Financial engine can run off the twin without any change to engine.py.
    """
    rows = []
    for m in state.get("monthly", []):
        rev = _num(m.get("revenue"))
        cost = _num(m.get("costs"))
        profit = rev - cost
        rows.append({
            "month": m.get("month", "?"),
            "revenue": rev,
            "costs": cost,
            "profit": profit,
            "margin": (profit / rev * 100) if rev else 0.0,
        })
    return rows


# ── Persistence ────────────────────────────────────────────────────────────────

# Multi-business (audit #16): every twin function accepts an optional
# business_id. When None (single-business accounts, or pre-migration-0023),
# behaviour is EXACTLY as before — scoped by user_id alone. When provided, the
# twin is keyed by (user_id, business_id) so each venture keeps separate books.

def _scoped(query, user_id: str, business_id: str | None):
    query = query.eq("user_id", user_id)
    if business_id is not None:
        query = query.eq("business_id", business_id)
    return query


def _books_for(db, user_id: str, business_id: str | None) -> str | None:
    """Which business's books a call means when it does not say.

    Several callers (hospitality, payroll, the WhatsApp bot) have no request
    context and pass no business. On a pre-0023 database None is right. On
    this one it is not: business_state is keyed (user_id, business_id), so a
    None rebuild could not be written at all, and a None read returned
    whichever business's row came back first. The answer is the default.
    """
    if business_id is not None or db is None:
        return business_id
    import businesses  # local: businesses has no imports of ours, but keep the graph flat
    return businesses.default_business_id(db, user_id)


def _load_state_row(db, user_id: str, business_id: str | None = None) -> dict | None:
    res = _scoped(db.table("business_state").select("*"), user_id, business_id).limit(1).execute()
    rows = getattr(res, "data", None) or []
    return rows[0] if rows else None


def rebuild(db, user_id: str, business_id: str | None = None) -> dict:
    """
    Replay the user's confirmed events into business_state and persist it.
    Returns the new state dict. Idempotent: calling it repeatedly yields the same
    row. This is the single function the pipeline calls after every publish/edit.
    """
    if db is None:
        raise RuntimeError("Supabase not configured — cannot rebuild the Digital Twin.")
    business_id = _books_for(db, user_id, business_id)

    # Preserve operator-seeded fields (opening cash, currency) across rebuilds.
    existing = _load_state_row(db, user_id, business_id) or {}
    opening_cash = _num(existing.get("opening_cash"))
    currency = existing.get("currency") or "ZMW"

    from db import fetch_all
    events = fetch_all(lambda: _scoped(
        db.table("business_events").select("*"), user_id, business_id
    ).eq("status", "confirmed").order("occurred_at", desc=False).order("id"))

    state = project(events, opening_cash=opening_cash, currency=currency)

    row = {"user_id": user_id, **state}
    if business_id is not None:
        row["business_id"] = business_id
        on_conflict = "user_id,business_id"
    else:
        on_conflict = "user_id"

    db.table("business_state").upsert(row, on_conflict=on_conflict).execute()
    log.info("[twin] rebuilt user=%s biz=%s events=%d cash=%.2f profit=%.2f",
             user_id, business_id, state["event_count"], state["cash"], state["total_profit"])
    return state


def get_state(db, user_id: str, business_id: str | None = None) -> dict:
    """Return the persisted twin row, or an empty state if none exists yet."""
    if db is None:
        return {"user_id": user_id, **_empty_state()}
    row = _load_state_row(db, user_id, _books_for(db, user_id, business_id))
    return row if row else {"user_id": user_id, **_empty_state()}


def seed(db, user_id: str, opening_cash: float | None = None, currency: str | None = None,
         business_id: str | None = None) -> dict:
    """
    Seed operator-provided baseline (Setup Wizard "initial cash" + currency), then
    rebuild so cash = opening_cash + net flow of events. Creates the twin row if it
    doesn't exist yet. Only the provided fields are changed.
    """
    if db is None:
        raise RuntimeError("Supabase not configured — cannot seed the Digital Twin.")
    business_id = _books_for(db, user_id, business_id)
    existing = _load_state_row(db, user_id, business_id) or {}
    patch = {"user_id": user_id}
    if business_id is not None:
        patch["business_id"] = business_id
    # The opening balance is money like any other: kept to the ngwee.
    patch["opening_cash"] = money.round_ngwee(opening_cash if opening_cash is not None
                                              else existing.get("opening_cash"))
    patch["currency"] = currency or existing.get("currency") or "ZMW"
    db.table("business_state").upsert(patch, on_conflict="user_id,business_id" if business_id is not None else "user_id").execute()
    return rebuild(db, user_id, business_id)  # recompute cash off the new opening balance
