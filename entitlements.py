"""
AI-BOS — Server-side tier entitlements.

The frontend gates features on `profiles.tier` (lib/tiers.ts `canAccess`), but a
client gate is only UX — a determined caller can hit the API directly. This
module is the AUTHORITATIVE mirror of that access map, enforced on the backend so
a Free account cannot obtain a paid capability by calling the API straight.

Scope (matches lib/tiers.ts exactly):
  • Free explicitly INCLUDES a preview of the Engine-1 sub-features
    (forecast / anomaly / variance / breakeven) — those are a listed Free
    inclusion and power the "locked but visible" teaser, so the backend serving
    Engine-1 data to Free is BY DESIGN and is not gated here.
  • The genuinely paid capabilities with no free preview are enforced:
    `ai_chat`, `engine2`, `engine3` (+ the Growth-only composites), Pro/Growth.

Tier comes from `profiles.tier`, read with the service-role client (db.get_db).
It is cached briefly to avoid a DB round-trip per request. `_grant_tier` calls
`invalidate()` after a payment so an upgrade takes effect immediately.
"""

import time
import logging
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from db import get_db

log = logging.getLogger("aibos.entitlements")

# Mirror of lib/tiers.ts ACCESS. Keep in lock-step with the frontend.
# Each paid tier is a strict superset of the one below.
# The ladder was re-cut on 22 Oct 2026 (owner's decision) so value climbs with
# price: payroll, the scheduled brief and reminders moved Pro -> Pro+,
# Hospitality moved Pro -> Growth, and sending invoices and inviting the team
# moved Free -> Pro.
#
# Find clients (find_clients.py): businesses found on the map or from a list,
# their websites read, the fit judged and the first message, follow-ups and
# answers written for the owner to send from their own email or WhatsApp. On
# Free from 7 to 9 Nov 2026. Since 9 Nov (owner's decision: it costs too much
# to give away for good) it is priced the way Explee prices it: Pro and up
# include credits a month, any plan can top up, and Free gets one free day
# from its first search, granted by find_clients.balance, not by this ladder.
_FREE: set[str] = set()
_PRO: set[str] = _FREE | {
    "find_clients",
    "forecast", "anomaly", "variance", "breakeven",
    "ai_chat", "full_history", "engine2", "engine3",
    # Creating and sending invoices with a payment link. Reading, settling and
    # cancelling invoices stays open on every plan, so money already owed is
    # never trapped, and the public pay page always works.
    "invoices",
    # Inviting staff and the accountant. Listing, changing and removing people
    # stays open, so an owner who drops to Free can still take access away.
    "team",
}
_PROPLUS: set[str] = _PRO | {
    "morning_brief", "chat_actions", "deliveries", "automation",
    "scheduled_brief", "schedule", "payroll",
}
_GROWTH: set[str] = _PROPLUS | {
    "cross_engine", "multi_location", "multi_business", "api_access",
    # The 13-week cash plan (cash_plan.py): known bills and collections, the
    # chance of running short, what fixes it, decisions tried on it, the group
    # view across businesses and the cash watch that warns ahead (16 Oct 2026).
    "cash_plan",
    # PROVISIONAL: the Hospitality (short-let PMS) vertical. When it becomes its
    # own add-on SKU, MOVE this out of _GROWTH into a dedicated grant path — a
    # one-line change. See lib/tiers.ts.
    "hospitality",
}

_ACCESS: dict[str, set[str]] = {
    "free": _FREE,
    "pro": _PRO,
    "proplus": _PROPLUS,
    "growth": _GROWTH,
}

# Flags reserved for features that DO NOT EXIST YET. They stay in the ladder
# above so the plan structure is documented in one place, but they grant
# nothing: can_access() denies them to every tier, including Growth.
#
# Why fail closed. Before this, can_access("growth", "multi_location") returned
# True. Nothing consumed it, so nothing was broken — but the first gate anyone
# wired on one of these would have silently handed Growth customers a feature
# with no implementation behind it. The reverse mistake (building it and
# forgetting to unlist it here) is caught loudly instead: the aibos guard
# scripts/check_unbuilt_features.py goes red the moment any UI references a
# flag that is still listed as unbuilt.
#
# Building one of these = delete it from this set, delete it from tiers.ts
# UNBUILT, delete it from tier_contract.json "unbuilt", push aibos-api first.
_UNBUILT: set[str] = {"multi_location", "api_access"}

# Lowest-first, used to find the cheapest tier that unlocks a feature.
_PAID_ORDER = ["pro", "proplus", "growth"]

_VALID_TIERS = set(_ACCESS.keys())

# Small TTL cache: user_id -> (tier, expires_at, detail). The detail keeps
# why and until when, so a cached answer still says a plan has lapsed and when
# it runs out instead of forgetting both for the rest of the minute.
_CACHE: dict[str, tuple] = {}
_TTL = 60.0
_CACHE_MAX = 5000


# A plan bought with mobile money is bought for a PERIOD (migration 0033 adds
# profiles.paid_until). The grant used to write the tier and nothing else, so a
# single K500 payment unlocked Pro for ever. After paid_until the plan keeps
# working through a short grace, then reads as Free until it is renewed.
# Admin grants and any row without paid_until never lapse.
GRACE_DAYS = 7


def _parse_ts(v):
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _missing_column(exc: Exception) -> bool:
    text = str(exc)
    return "PGRST204" in text or "42703" in text or "does not exist" in text or "schema cache" in text


def invalidate(user_id: str) -> None:
    """Drop a cached tier so the next lookup re-reads it (call after a grant)."""
    _CACHE.pop(user_id, None)
    _KEPT_CACHE.pop(user_id, None)


def tier_detail(user_id: str) -> dict:
    """The caller's tier AND how we know it — the answer /me/entitlements gives.

    `reason` is the whole point. "free" is the same word whether the owner is
    genuinely on the Free plan, has no profile row yet, or the database could not
    be read at all, and those three need very different responses. Collapsing
    them is what let a paying customer be told to upgrade to the plan they had
    already bought, with nothing anywhere saying why.

      ok       — a row was read; `tier` is what it says.
      provisioned — no row existed, so one was created on Free.
      unreadable  — the row could not be read (no database, or a key without
                    rights). We fail OPEN to the last tier we saw and never
                    cache the guess.
    """
    if not user_id:
        return {"tier": "free", "reason": "ok", "row": False}

    hit = _CACHE.get(user_id)
    if hit and time.time() < hit[1]:
        extra = hit[2] if len(hit) > 2 else {}
        return {"tier": hit[0], "reason": "ok", "row": True, **extra, "cached": True}

    db = get_db()
    if db is None:
        log.warning("[entitlements] no database — cannot establish tier for %s", user_id)
        return {"tier": hit[0] if hit else "free", "reason": "unreadable", "row": False,
                "note": "Supabase is not configured on the API, so no plan can be read."}

    try:
        try:
            res = (db.table("profiles").select("tier,tier_source,paid_until")
                   .eq("id", user_id).limit(1).execute())
        except Exception as e:  # noqa: BLE001
            if not _missing_column(e):
                raise
            # Migration 0033 not run yet: plans simply do not lapse.
            res = db.table("profiles").select("tier").eq("id", user_id).limit(1).execute()
        rows = getattr(res, "data", None) or []
    except Exception as e:  # noqa: BLE001 — infra error → fail open, don't cache
        log.warning("[entitlements] tier lookup failed for %s: %s", user_id, e)
        return {"tier": hit[0] if hit else "free", "reason": "unreadable", "row": False,
                "note": f"The database refused the read: {e}"}

    if not rows:
        # The caller's token was verified against THIS Supabase project, so the
        # account exists; only the profile row is missing. Create it rather than
        # answering "free" forever to a row that will never appear on its own.
        #
        # If this insert is also refused, the key cannot write either — that is
        # the anon-key misconfiguration, not a new customer, and saying "Free"
        # would be a guess dressed as a fact.
        try:
            db.table("profiles").insert({"id": user_id}).execute()
            log.info("[entitlements] provisioned a missing profiles row for %s", user_id)
            _cache_put(user_id, "free")
            return {"tier": "free", "reason": "provisioned", "row": True}
        except Exception as e:  # noqa: BLE001
            log.error("[entitlements] no profile row for %s and it could not be "
                      "created: %s — treating the plan as unknown, not Free", user_id, e)
            return {"tier": hit[0] if hit else "free", "reason": "unreadable", "row": False,
                    "note": "No profile row could be read or created. If this is a "
                            "live account, SUPABASE_SERVICE_KEY is probably the anon "
                            "key rather than the service_role key. See /health."}

    value = rows[0].get("tier")
    tier = value if value in _VALID_TIERS else "free"
    if value and value not in _VALID_TIERS:
        log.warning("[entitlements] profiles.tier for %s is %r, which is not a plan "
                    "this build knows about — treating as free", user_id, value)
    source = rows[0].get("tier_source")
    until = _parse_ts(rows[0].get("paid_until")) if source in ("payment", "gift") else None
    # A plan given free (gifts.py) ends on its day: the week of grace is for a
    # payment running late, and a gift has nothing to be late with.
    grace = timedelta(days=0 if source == "gift" else GRACE_DAYS)
    if tier != "free" and until is not None:
        if datetime.now(timezone.utc) > until + grace:
            # Cached like any answer: a renewal calls invalidate().
            lapsed = {"reason": "expired", "paid_tier": tier, "paid_until": until.isoformat(),
                      "note": f"The {_TIER_LABEL.get(tier, tier)} plan ran until "
                              f"{until.strftime('%d %B %Y')}. Renew it to switch everything back on."}
            _cache_put(user_id, "free", lapsed)
            return {"tier": "free", "row": True, **lapsed}
    # A running gift is not "paid up to": the app's renewal strip reads
    # paid_until, so a gift's end goes out under its own name.
    if until is not None and source == "gift":
        extra = {"gift_until": until.isoformat()}
    else:
        extra = {"paid_until": until.isoformat()} if until is not None else {}
    _cache_put(user_id, tier, extra)
    return {"tier": tier, "reason": "ok", "row": True, **extra}


def _cache_put(user_id: str, tier: str, extra: dict | None = None) -> None:
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[user_id] = (tier, time.time() + _TTL, extra or {})


def user_tier(user_id: str) -> str:
    """Return the caller's tier ('free'|'pro'|'proplus'|'growth').

    Reads profiles.tier via the service-role client. On an INFRASTRUCTURE error
    (Supabase unreachable, or a key that cannot read) we fail OPEN to the last
    known tier, or 'free' if none — a brief outage must never lock out a paying
    customer, and the auth layer has already proven the caller's identity.

    Callers that need to explain themselves to a human should use tier_detail().
    """
    return tier_detail(user_id)["tier"]


def can_access(tier: str, feature: str) -> bool:
    if feature in _UNBUILT:
        return False
    return feature in _ACCESS.get(tier, set())


# ── Kept from before the re-cut (28 October 2026) ─────────────────────────────
# The ladder re-cut of 22 October moved payroll from Pro to Pro+. A Pro owner
# who was already running payroll on AI-BOS would have found it locked the next
# payday: the one thing their staff and ZRA depend on, taken away from a plan
# they were still paying for. Taking away what someone already uses pushes them
# out, not up. So a Pro account that ran payroll before the re-cut keeps it on
# Pro. Everyone else follows the ladder: new Pro owners need Pro+ for payroll.
RECUT_ON = "2026-10-22"
_KEPT_ON_PRO = ("payroll",)
_KEPT_CACHE: dict[str, tuple[frozenset, float]] = {}


def kept_features(user_id: str, tier: str) -> frozenset:
    """Features this account keeps although its plan no longer includes them.
    Only Pro keeps anything; a lapsed plan reads as Free and keeps nothing."""
    if tier != "pro" or not user_id:
        return frozenset()
    hit = _KEPT_CACHE.get(user_id)
    if hit and time.time() < hit[1]:
        return hit[0]
    db = get_db()
    if db is None:
        return frozenset()
    try:
        rows = (db.table("payroll_runs").select("id").eq("user_id", user_id)
                .lt("created_at", RECUT_ON).limit(1).execute())
        kept = frozenset(_KEPT_ON_PRO) if (getattr(rows, "data", None) or []) else frozenset()
    except Exception as e:  # noqa: BLE001 — not established is not kept; never cached
        log.info("[entitlements] kept features not read for %s: %s", user_id, e)
        return frozenset()
    if len(_KEPT_CACHE) >= _CACHE_MAX:
        _KEPT_CACHE.clear()
    _KEPT_CACHE[user_id] = (kept, time.time() + _TTL)
    return kept


def account_can(user_id: str, feature: str, tier: str | None = None) -> bool:
    """can_access for one account: its plan, plus anything it kept."""
    tier = tier if tier is not None else user_tier(user_id)
    return can_access(tier, feature) or (feature not in _UNBUILT and feature in kept_features(user_id, tier))


def _required_tier(feature: str) -> str:
    """Lowest paid tier that unlocks a feature (for the upgrade message)."""
    for t in _PAID_ORDER:
        if feature in _ACCESS[t]:
            return t
    return "growth"


# Display names for the 402 message ("proplus" is not a word an owner reads).
_TIER_LABEL = {"free": "Free", "pro": "Pro", "proplus": "Pro+", "growth": "Growth"}


# Human labels for the paid capabilities, used in the 402 message.
_FEATURE_LABEL = {
    "ai_chat":   "the AI CFO chat",
    "engine2":   "Customer intelligence (Engine 2)",
    "engine3":   "Operations intelligence (Engine 3)",
    "cross_engine":   "the cross-engine composite score",
    "multi_location": "multiple locations",
    "multi_business": "running multiple businesses",
    "cash_plan":      "the 13-week cash plan",
    "forecast":  "forecasting",
    "anomaly":   "anomaly detection",
    "variance":  "variance analysis",
    "breakeven": "breakeven analysis",
    "full_history":   "complete history",
    "scheduled_brief": "the scheduled AI brief",
    "schedule":       "recurring schedules & reminders",
    "payroll":        "payroll (PAYE, NAPSA & net pay)",
    "hospitality":    "the Hospitality property-management module",
    "find_clients":   "Find clients",
    "morning_brief":  "the Morning Brief",
    "chat_actions":   "recording from the chat",
    "deliveries":     "expected-delivery tracking",
    "automation":     "automation proposals",
    "api_access":     "API access",
    "invoices":       "sending invoices with a payment link",
    "team":           "inviting your staff and accountant",
}


# ── Free-tier chat taster (audit #24) ─────────────────────────────────────────
# Free gets a taste of the flagship: N questions per UTC day, counted
# server-side in usage_events (event='chat_taster', service-role writes).
# Deny-safe: if the count can't be established, the taster is NOT granted —
# the paid gate stays authoritative.

CHAT_TASTER_PER_DAY = 3


def chat_taster(db, user_id: str, limit: int = CHAT_TASTER_PER_DAY,
                qid: str | None = None) -> tuple[bool, int]:
    """Try to consume one taster question. Returns (allowed, used_today_after).
    Counts before writing so the limit can never be raced far past.

    `qid` identifies the QUESTION the owner typed, not the HTTP request. The
    client POSTs /chat/stream and falls back to /chat whenever streaming fails,
    so one question arrives here twice; charging both turned "3 free questions
    a day" into 1–2 and told owners their questions were spent after two. A
    repeat of a qid already counted today is allowed WITHOUT charging again.
    """
    if db is None or not user_id:
        return False, 0
    try:
        from datetime import datetime, timezone
        day_start = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00+00:00")
        res = (db.table("usage_events").select("id", count="exact", head=True)
               .eq("user_id", user_id).eq("event", "chat_taster")
               .gte("created_at", day_start).execute())
        used = int(getattr(res, "count", None) or 0)

        # Already charged for this same question (the streaming retry) → let it
        # through free. Checked before the limit so the fallback still works on
        # the question that spent the last allowance.
        if qid:
            dup = (db.table("usage_events").select("id", count="exact", head=True)
                   .eq("user_id", user_id).eq("event", "chat_taster")
                   .eq("meta->>qid", qid)
                   .gte("created_at", day_start).execute())
            if int(getattr(dup, "count", None) or 0) > 0:
                return True, used

        if used >= limit:
            return False, used
        db.table("usage_events").insert(
            {"user_id": user_id, "event": "chat_taster",
             "meta": {"qid": qid} if qid else {}}).execute()
        return True, used + 1
    except Exception as e:  # noqa: BLE001 — infra error → no free ride, gate stands
        log.warning("[entitlements] chat taster check failed for %s: %s", user_id, e)
        return False, 0


def chat_taster_used(db, user_id: str) -> int | None:
    """Free questions already used today (the count chat_taster keeps), without
    using one. None when it cannot be read."""
    if db is None or not user_id:
        return None
    try:
        from datetime import datetime, timezone
        day_start = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00+00:00")
        res = (db.table("usage_events").select("id", count="exact", head=True)
               .eq("user_id", user_id).eq("event", "chat_taster")
               .gte("created_at", day_start).execute())
        return int(getattr(res, "count", None) or 0)
    except Exception as e:  # noqa: BLE001
        log.warning("[entitlements] chat taster count failed for %s: %s", user_id, e)
        return None


def paying_account(user_id: str, acting_as: str | None = None) -> str:
    """The account whose PLAN applies to this caller.

    A plan belongs to a business, not to a person. When an owner on Pro invites
    a member of staff, that member signs in on their own Free account — and
    every gate that asked about the CALLER told them to upgrade a business they
    do not own and cannot pay for. The owner had already paid for exactly the
    thing their staff were being blocked from.

    Most gates already asked about the tenant. Some asked about the caller, and
    the difference is invisible until somebody is invited. Resolved here so
    there is one answer.

    Falls back to the caller's own id when membership cannot be resolved, which
    is also the right answer for the ordinary case of an owner working alone.
    """
    if not user_id:
        return user_id
    try:
        import membership  # local import: membership imports db, not this module
        return membership.resolve_context(user_id, acting_as=acting_as).tenant or user_id
    except Exception as e:  # noqa: BLE001 — pre-0022 / infra → owner-of-self
        log.info("[entitlements] could not resolve the paying account for %s: %s", user_id, e)
        return user_id


def require_feature_for_caller(user_id: str, feature: str, acting_as: str | None = None) -> str:
    """Gate on the plan of the business this caller works in, not their own."""
    return require_feature(paying_account(user_id, acting_as), feature)


def _sentence(label: str) -> str:
    """Capitalise the first letter and leave the rest alone.

    str.capitalize() lower-cases everything after the first character, which
    turned "Customer intelligence (Engine 2)" into "(engine 2)" and
    "the Hospitality property-management module" into "hospitality". Product
    names are not decoration; a message that mangles them reads like a bug even
    when the gate behind it is right."""
    return label[:1].upper() + label[1:] if label else label


def features_for(tier: str) -> list[str]:
    """Everything `tier` actually unlocks today, unbuilt flags excluded."""
    return sorted(f for f in _ACCESS.get(tier, set()) if f not in _UNBUILT)


def require_feature(user_id: str, feature: str) -> str:
    """Raise 402 unless the caller's tier unlocks `feature`. Returns the tier."""
    detail = tier_detail(user_id)
    tier = detail["tier"]
    # An unbuilt feature is not an upsell. Telling a Growth customer to
    # "upgrade to Growth" for something nobody has written is the same class of
    # lie as telling a Free owner their spent taster "is a Pro feature".
    if feature in _UNBUILT:
        label = _FEATURE_LABEL.get(feature, feature)
        raise HTTPException(
            status_code=501,
            detail=f"{label.capitalize()} is not built yet — it is on the roadmap, "
                   "not in your plan. You have not been charged for it.",
        )
    if not can_access(tier, feature) and feature not in kept_features(user_id, tier):
        need = _required_tier(feature)
        need_label = _TIER_LABEL.get(need, need.capitalize())
        label = _sentence(_FEATURE_LABEL.get(feature, feature))

        if detail.get("reason") == "expired":
            raise HTTPException(
                status_code=402,
                detail=f"{label} is locked because {detail.get('note') or 'the paid plan has ended.'}",
            )

        # Do not sell an upgrade we are not sure they need. When the plan could
        # not be read, "upgrade to Pro" is a guess aimed at someone who may
        # already have paid — say what actually happened instead.
        if detail.get("reason") == "unreadable":
            raise HTTPException(
                status_code=503,
                detail=f"{label} is locked because your plan could not be read "
                       "just now, not because of what you pay. This is a fault on "
                       "our side, not a change to your plan. Try again in a moment.",
            )

        raise HTTPException(
            status_code=402,
            detail=f"{label} is a {need_label} feature. "
                   f"Upgrade to {need_label} to unlock it.",
        )
    return tier
