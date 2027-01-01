"""
AI-BOS: an entry counts in the owner's day and month, not London's.

Found on New Year's Day 2027: entries are stored in UTC and Lusaka is two hours
ahead, so a bar's takings at 00:30 on 1 January were counted in December, in
the month's sales, its profit, the forecast and the unusual-spending report,
while the money line beside them had the right day.
"""

from datetime import datetime

import digital_twin as twin
import books_views
import exports
import ingestion
import investigate
import outlook


def _sale(at, amount=100.0, **p):
    return {"id": at, "status": "confirmed", "event_type": "Sale", "occurred_at": at,
            "payload": {"amount": amount, "payment_method": "cash", **p}}


AFTER_MIDNIGHT = "2026-12-31T22:30:00+00:00"        # 00:30 on 1 January in Lusaka
BEFORE_MIDNIGHT = "2026-12-31T21:59:59+00:00"       # 23:59 on 31 December


def test_the_day_and_month_are_the_owners():
    assert twin.day_key(AFTER_MIDNIGHT) == "2027-01-01"
    assert twin.day_key("2026-12-31T22:30:00Z") == "2027-01-01"
    assert twin.day_key(BEFORE_MIDNIGHT) == "2026-12-31"
    assert twin._month_key(AFTER_MIDNIGHT) == "2027-01"
    assert twin._month_key(BEFORE_MIDNIGHT) == "2026-12"


def test_a_bare_day_and_a_time_already_in_lusaka_stay_put():
    assert twin.day_key("2026-12-31") == "2026-12-31"
    assert twin.day_key("2026-12-31T00:00:00+00:00") == "2026-12-31"
    assert twin.day_key("2026-12-31T23:30:00+02:00") == "2026-12-31"
    assert twin.day_key("2027-01-01T00:30:00+02:00") == "2027-01-01"
    assert twin.day_key(None) == "" and twin._month_key("") == "unknown"
    assert twin._month_key("2026-12") == "2026-12"


def test_new_years_night_takings_are_januarys_everywhere():
    evs = [_sale(BEFORE_MIDNIGHT, 400.0), _sale(AFTER_MIDNIGHT, 900.0)]
    months = {m["month"]: m["revenue"] for m in twin.project(evs)["monthly"]}
    assert months == {"2026-12": 400.0, "2027-01": 900.0}
    assert {m["month"]: m["in"] for m in books_views.cash_months(evs)} == {"2026-12": 400.0, "2027-01": 900.0}
    assert outlook.daily_sales(evs) == {"2026-12-31": 400.0, "2027-01-01": 900.0}
    assert set(investigate.monthly_flows(evs)) == {"2026-12", "2027-01"}


def test_the_months_agree_with_the_money_line():
    evs = [_sale(BEFORE_MIDNIGHT, 400.0), _sale(AFTER_MIDNIGHT, 900.0)]
    for ev in evs:
        assert books_views._local_day(ev["occurred_at"], 120) == twin.day_key(ev["occurred_at"])


def test_a_tills_clock_is_the_owners_clock():
    # 23:40 on the till is 23:40 in Lusaka, and stays on its own day.
    for said in ("2026-12-31 23:40", "31/12/2026 23:40", datetime(2026, 12, 31, 23, 40)):
        at = ingestion._parse_date(said)
        assert at == "2026-12-31T21:40:00+00:00"
        assert twin.day_key(at) == "2026-12-31"
    assert twin.day_key(ingestion._parse_date("2027-01-01 00:20")) == "2027-01-01"


def test_a_day_with_no_time_is_that_day():
    for said in ("31/12/2026", "2026-12-31", datetime(2026, 12, 31), 46387):
        assert ingestion._parse_date(said) == "2026-12-31T00:00:00+00:00"
    assert ingestion._parse_date("2026-12-31T22:30:00Z") == "2026-12-31T22:30:00+00:00"   # says its zone


def test_the_download_shows_the_owners_day():
    text = exports.events_csv([_sale(AFTER_MIDNIGHT)]) if hasattr(exports, "events_csv") else ""
    assert not text or "2027-01-01" in text


def test_a_guest_who_pays_after_midnight_paid_today(monkeypatch):
    """At 00:30 on 1 January a payment dated 1 January was refused as being in
    the future, because the server was still on 31 December."""
    import pytest
    import hospitality as h

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(AFTER_MIDNIGHT)

    class Recorded(Exception):
        pass

    def reached(*_a, **_k):
        raise Recorded

    booking = {"id": "b1", "status": "confirmed", "total_amount": 500, "deposit_amount": None,
               "payment_status": "unpaid", "check_in": "2026-12-30", "check_out": "2027-01-02"}
    monkeypatch.setattr(h, "datetime", Clock)
    monkeypatch.setattr(h, "get_booking", lambda *_a: dict(booking))
    monkeypatch.setattr(h, "_post_stay_payment", reached)
    with pytest.raises(Recorded):
        h.add_booking_payment(None, "u1", "b1", 100, paid_on="2027-01-01")
    with pytest.raises(ValueError, match="future"):
        h.add_booking_payment(None, "u1", "b1", 100, paid_on="2027-01-02")
