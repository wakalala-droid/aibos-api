"""
ai_questions.py: how many questions AI-BOS's AI can still answer today, for
everyone on AI-BOS.

The owner, 1 Dec 2026: "a circle ... that shows the number of questions left
we can ask in a day ... so that way we can be clear and know how many
questions we actually have in a day across all the users."

Every question that reaches the model passes main._charge_ai_question, the
one gate. That covers the chat, the sphere's ask_aibos (which asks through the
chat) and the data studio. The gate notes each question here as one
usage_events row (event 'ai_question'), and a streaming retry of the same
question (its qid) is not counted twice.

The day is Google's. The free Gemini allowance is per model and comes back at
midnight Pacific (10:00 in Lusaka in the northern winter, 09:00 otherwise).

How many questions fit in a day: AI_QUESTIONS_PER_DAY when it is set.
Otherwise it is worked out from AI_FREE_REQUESTS_PER_MODEL (20 by default,
Google's free table in Oct 2026) on each model in the chat's fallback chain, at
about three requests a question (the model, a lookup, the answer).

Receipts, voice notes and the brief draw on the same models, so the count is
an estimate that errs high. When the AI's last word today is that its
allowance is spent, it is 0 until the reset.

It reads counts only. Nothing here ever asks the AI.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone

log = logging.getLogger("aibos.ai_questions")

EVENT = "ai_question"
REQUESTS_PER_QUESTION = 3
FREE_REQUESTS_PER_MODEL = 20
# llm.failure_kind words for an allowance that will not come back before the reset.
_SPENT = ("allowance spent for today", "paid budget spent")


def _pacific():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/Los_Angeles")
    except Exception:  # noqa: BLE001 - no timezone data on the box: Pacific standard time
        return timezone(timedelta(hours=-8))


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def day_start(now: datetime | None = None) -> datetime:
    """The last midnight Pacific (when Google gave the allowance back), in UTC."""
    now = now or datetime.now(timezone.utc)
    here = now.astimezone(_pacific())
    return here.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def resets_at(now: datetime | None = None) -> datetime:
    """The next midnight Pacific, in UTC."""
    now = now or datetime.now(timezone.utc)
    here = now.astimezone(_pacific())
    nxt = (here + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.astimezone(timezone.utc)


def per_day() -> int:
    """Questions a day across everyone (see the top of this file)."""
    raw = (os.environ.get("AI_QUESTIONS_PER_DAY") or "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    try:
        import llm
        models = {m for m in (llm.chat_model(), *llm.fallback_models()) if m}
    except Exception:  # noqa: BLE001 - no AI set up: one model's worth
        models = set()
    try:
        per_model = max(0, int(os.environ.get("AI_FREE_REQUESTS_PER_MODEL") or FREE_REQUESTS_PER_MODEL))
    except ValueError:
        per_model = FREE_REQUESTS_PER_MODEL
    return max(1, len(models)) * per_model // REQUESTS_PER_QUESTION


def note(db, user_id: str, qid: str | None = None, now: datetime | None = None) -> None:
    """Count one question, never twice for the same qid. Never raises: a count
    that fails must not stop the answer."""
    if db is None or not user_id:
        return
    try:
        start = _iso(day_start(now))
        if qid:
            dup = (db.table("usage_events").select("id", count="exact", head=True)
                   .eq("event", EVENT).eq("meta->>qid", qid).gte("created_at", start).execute())
            if int(getattr(dup, "count", None) or 0) > 0:
                return
        db.table("usage_events").insert(
            {"user_id": user_id, "event": EVENT, "meta": {"qid": qid} if qid else {}}).execute()
    except Exception as e:  # noqa: BLE001
        log.warning("[ai_questions] a question was not counted: %s", e)


def asked_today(db, now: datetime | None = None) -> int | None:
    """Questions asked since the reset, by everyone. None when unreadable."""
    if db is None:
        return None
    try:
        res = (db.table("usage_events").select("id", count="exact", head=True)
               .eq("event", EVENT).gte("created_at", _iso(day_start(now))).execute())
        return int(getattr(res, "count", None) or 0)
    except Exception as e:  # noqa: BLE001
        log.warning("[ai_questions] the count could not be read: %s", e)
        return None


def spent(now: datetime | None = None, last: dict | None = None) -> bool:
    """The AI's last word since the reset was that its allowance is spent."""
    if last is None:
        try:
            import llm
            last = llm.last_outcome() or {}
        except Exception:  # noqa: BLE001
            return False
    failed, why, answered = last.get("failed_at"), last.get("failure"), last.get("answered_at")
    if not failed or why not in _SPENT:
        return False
    if str(failed) < _iso(day_start(now)):
        return False
    return not answered or str(answered) < str(failed)


def questions_left(db, now: datetime | None = None, last: dict | None = None) -> dict:
    """The day's shared allowance: how many a day, asked so far, left, and when it comes back."""
    total = per_day()
    asked = asked_today(db, now)
    out = spent(now, last)
    if out:
        left = 0
    elif asked is None:
        left = None
    else:
        left = max(0, total - asked)
    return {"per_day": total, "asked_today": asked, "left": left, "spent": out,
            "resets_at": _iso(resets_at(now))}
