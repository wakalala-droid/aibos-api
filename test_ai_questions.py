"""
The day's shared AI allowance (ai_questions.py): the ring in the chat and
beside the talking sphere (owner, 1 Dec 2026).
"""

from datetime import datetime, timezone

import ai_questions as aq


class _Q:
    def __init__(self, db, op, payload=None, head=False):
        self.db, self.op, self.payload, self.head = db, op, payload, head
        self.eqs, self.gtes = {}, {}

    def eq(self, k, v):
        self.eqs[k] = v
        return self

    def gte(self, k, v):
        self.gtes[k] = v
        return self

    def execute(self):
        class R:
            data: list = []
            count = None
        out = R()

        def field(r, k):
            if k.startswith("meta->>"):
                return (r.get("meta") or {}).get(k[7:])
            return r.get(k)
        if self.op == "insert":
            self.db.rows.append({"created_at": self.db.clock, **self.payload})
            return out
        hit = [r for r in self.db.rows
               if all(field(r, k) == v for k, v in self.eqs.items())
               and all(str(field(r, k)) >= str(v) for k, v in self.gtes.items())]
        out.count = len(hit)
        return out


class _DB:
    def __init__(self, clock="2026-12-01T09:00:00+00:00"):
        self.rows, self.clock = [], clock

    def table(self, name):
        assert name == "usage_events"
        db = self

        class T:
            def select(self, *_, count=None, head=False): return _Q(db, "select", head=head)
            def insert(self, row): return _Q(db, "insert", row)
        return T()


# 1 Dec 2026, 09:00 UTC: 01:00 in California, so the day began at 08:00 UTC.
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def test_the_day_is_googles_midnight_pacific():
    assert aq.day_start(NOW) == datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    assert aq.resets_at(NOW) == datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
    # Before 08:00 UTC it is still yesterday in California.
    early = datetime(2026, 12, 1, 7, 59, tzinfo=timezone.utc)
    assert aq.day_start(early) == datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)


def test_every_question_counts_once_across_everyone(monkeypatch):
    monkeypatch.setenv("AI_QUESTIONS_PER_DAY", "30")
    db = _DB()
    aq.note(db, "shop-a", "q1", NOW)
    aq.note(db, "shop-a", "q1", NOW)          # the streaming retry of the same question
    aq.note(db, "shop-b", "q2", NOW)
    aq.note(db, "shop-b", None, NOW)          # the data studio sends no qid
    assert aq.asked_today(db, NOW) == 3
    left = aq.questions_left(db, NOW, last={})
    assert left["per_day"] == 30 and left["asked_today"] == 3 and left["left"] == 27
    assert left["resets_at"] == "2026-12-02T08:00:00+00:00" and left["spent"] is False
    # Yesterday's questions do not count against today.
    old = _DB(clock="2026-12-01T07:00:00+00:00")
    aq.note(old, "shop-a", "q0", NOW)
    assert aq.asked_today(old, NOW) == 0


def test_never_below_zero_and_zero_when_the_ai_says_it_is_spent(monkeypatch):
    monkeypatch.setenv("AI_QUESTIONS_PER_DAY", "2")
    db = _DB()
    for i in range(3):
        aq.note(db, "shop", f"q{i}", NOW)
    assert aq.questions_left(db, NOW, last={})["left"] == 0
    monkeypatch.setenv("AI_QUESTIONS_PER_DAY", "40")
    spent = {"failed_at": "2026-12-01T08:30:00+00:00", "failure": "allowance spent for today",
             "answered_at": "2026-12-01T08:10:00+00:00"}
    out = aq.questions_left(db, NOW, last=spent)
    assert out["left"] == 0 and out["spent"] is True
    # Answered again after it failed, or failed before the reset: not spent.
    assert aq.spent(NOW, {**spent, "answered_at": "2026-12-01T08:40:00+00:00"}) is False
    assert aq.spent(NOW, {**spent, "failed_at": "2026-12-01T07:30:00+00:00", "answered_at": None}) is False
    # A model that only stopped answering is not a spent allowance.
    assert aq.spent(NOW, {**spent, "failure": "not answering"}) is False


def test_the_default_is_the_free_allowance_over_the_chain(monkeypatch):
    monkeypatch.delenv("AI_QUESTIONS_PER_DAY", raising=False)
    monkeypatch.setenv("AI_FREE_REQUESTS_PER_MODEL", "20")
    import llm
    monkeypatch.setattr(llm, "chat_model", lambda: "gemini-3.6-flash")
    monkeypatch.setattr(llm, "fallback_models", lambda: ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
                                                         "gemini-2.5-flash-lite", "gemini-3-flash-preview"])
    assert aq.per_day() == 5 * 20 // 3


def test_the_route_gives_the_shared_count_and_a_free_accounts_own(monkeypatch):
    from fastapi import HTTPException
    from fastapi.testclient import TestClient
    import auth
    import entitlements
    import main
    monkeypatch.setenv("AI_QUESTIONS_PER_DAY", "30")
    db = _DB(clock=aq._iso(datetime.now(timezone.utc)))
    aq.note(db, "shop-a", "q1")
    monkeypatch.setattr(main, "get_db", lambda: db)
    monkeypatch.setattr(entitlements, "paying_account", lambda uid, acting=None: uid)
    monkeypatch.setattr(entitlements, "chat_taster_used", lambda d, uid: 1)
    main.app.dependency_overrides[auth.require_user] = lambda: "free-shop"

    def no_chat(uid, feature, acting=None):
        raise HTTPException(status_code=402, detail="Pro")
    monkeypatch.setattr(entitlements, "require_feature_for_caller", no_chat)
    try:
        r = TestClient(main.app).get("/ai/questions-left")
        body = r.json()
        assert r.status_code == 200 and body["left"] == 29 and body["per_day"] == 30
        assert body["own_left"] == 2 and body["own_per_day"] == 3
        # A paid account has no allowance of its own: only the shared one.
        monkeypatch.setattr(entitlements, "require_feature_for_caller", lambda uid, f, a=None: uid)
        body = TestClient(main.app).get("/ai/questions-left").json()
        assert body["own_left"] is None and body["left"] == 29
    finally:
        main.app.dependency_overrides.pop(auth.require_user, None)


def test_the_one_gate_counts_every_question(monkeypatch):
    import entitlements
    import main
    db = _DB(clock=aq._iso(datetime.now(timezone.utc)))
    monkeypatch.setattr(main, "get_db", lambda: db)
    monkeypatch.setattr(entitlements, "paying_account", lambda uid, acting=None: uid)
    monkeypatch.setattr(entitlements, "require_feature_for_caller", lambda uid, f, a=None: uid)
    assert main._charge_ai_question("paid-shop", None, "q-paid") is None
    assert main._charge_ai_question("paid-shop", None, "q-paid") is None   # its streaming retry
    assert aq.asked_today(db) == 1


def test_counting_never_breaks_and_never_guesses():
    class Boom:
        def table(self, name): raise RuntimeError("db down")
    aq.note(Boom(), "shop", "q", NOW)          # no exception
    assert aq.asked_today(Boom(), NOW) is None
    assert aq.questions_left(Boom(), NOW, last={})["left"] is None
    assert aq.asked_today(None, NOW) is None
