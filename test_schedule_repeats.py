"""
AI-BOS: a repeating item on the Schedule keeps its day and its dates.

Found in the New Year audit (1 January 2027):
  • something due on the 31st, ticked off in January, moved to 28 February and
    then stayed on the 28th of every month after it;
  • a repeat nobody ticked off filled its list with days gone by, so after 120
    days (or a year, for a weekly one) nothing ahead of it showed any more.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import schedule_items as sched

UTC = timezone.utc
NOW = datetime(2027, 1, 1, 12, tzinfo=UTC)


def _item(start, freq="monthly", interval=1, **rec):
    return {"id": "i1", "title": "Rent", "status": "scheduled", "kind": "payment_due",
            "starts_at": start, "recurrence": {"freq": freq, "interval": interval, **rec}}


class _Rows:
    """One table of rows, enough for set_status and list_items."""

    def __init__(self, rows):
        self.rows, self.act, self.body, self.where = rows, None, None, {}

    def table(self, _):
        return _Rows.__new__(_Rows)._bind(self.rows)

    def _bind(self, rows):
        self.rows, self.act, self.body, self.where = rows, "select", None, {}
        return self

    def select(self, *_):
        return self

    def insert(self, body):
        self.act, self.body = "insert", body
        return self

    def update(self, body):
        self.act, self.body = "update", body
        return self

    def eq(self, k, v):
        self.where[k] = v
        return self

    def neq(self, *_):
        return self

    def order(self, *_, **__):
        return self

    def limit(self, *_):
        return self

    def execute(self):
        if self.act == "insert":
            self.rows.append({"id": f"c{len(self.rows)}", **self.body})
            return NS(data=[self.rows[-1]])
        hit = [r for r in self.rows if all(r.get(k) == v for k, v in self.where.items())]
        if self.act == "update":
            for r in hit:
                r.update(self.body)
        return NS(data=[dict(r) for r in hit])


def test_the_31st_comes_back_after_a_short_month():
    row = {**_item("2027-01-31T08:00:00+00:00"), "user_id": "u"}
    db = _Rows([row])
    days = []
    for _ in range(5):
        sched.set_status(db, "u", "i1", "done")
        days.append(row["starts_at"][5:10])
    assert days == ["02-28", "03-31", "04-30", "05-31", "06-30"]


def test_moving_it_by_hand_moves_it():
    # Kept on the 31st by February, then the owner moves it to the 15th.
    it = _item("2027-03-15T08:00:00+00:00", day=31)
    got = sched.expand_occurrences(it, NOW, NOW + timedelta(days=170))
    assert [o.day for o in got] == [15, 15, 15, 15]


def test_the_kept_day_survives_being_saved_again():
    assert sched.validate_recurrence({"freq": "monthly", "day": 31}) == {"freq": "monthly", "interval": 1, "day": 31}
    assert "day" not in sched.validate_recurrence({"freq": "weekly", "day": 31})
    assert "day" not in sched.validate_recurrence({"freq": "monthly", "day": "x"})


def test_just_after_midnight_on_the_first_stays_on_the_first():
    # 01:00 in Lusaka on 1 May is 23:00 on 30 April in UTC.
    got = sched.expand_occurrences(_item("2027-04-30T23:00:00+00:00"), NOW, NOW + timedelta(days=250))
    assert [(o + timedelta(hours=2)).day for o in got] == [1] * len(got) and len(got) >= 4


def test_a_daily_item_nobody_ticks_off_still_shows_what_is_ahead():
    got = sched.open_occurrences(_item("2026-08-01T08:00:00+00:00", "daily"), NOW, NOW + timedelta(days=60))
    assert got[0] == datetime(2026, 8, 1, 8, tzinfo=UTC)          # the one waiting longest leads
    ahead = [o for o in got if o > NOW]
    assert len(ahead) == 60 and ahead[0] == datetime(2027, 1, 2, 8, tzinfo=UTC)
    assert got == sorted(set(got))


def test_a_weekly_item_older_than_a_year_still_shows_what_is_ahead():
    got = sched.open_occurrences(_item("2025-06-06T08:00:00+00:00", "weekly"), NOW, NOW + timedelta(days=60))
    assert len([o for o in got if o > NOW]) == 8


def test_a_daily_reminder_still_goes_out_years_later():
    it = _item("2023-01-01T08:00:00+00:00", "daily")
    got = sched.expand_occurrences(it, NOW - timedelta(hours=8), NOW)
    assert got == [datetime(2027, 1, 1, 8, tzinfo=UTC)]


def test_every_second_week_keeps_its_rhythm():
    it = _item("2026-12-04T08:00:00+00:00", "weekly", 2)
    got = sched.expand_occurrences(it, NOW, NOW + timedelta(days=30))
    assert [o.date().isoformat() for o in got] == ["2027-01-01", "2027-01-15", "2027-01-29"][1:]


def test_until_still_ends_it():
    it = _item("2026-12-10T08:00:00+00:00", until="2027-02-28")
    got = sched.open_occurrences(it, NOW, NOW + timedelta(days=180))
    assert [o.date().isoformat() for o in got] == ["2026-12-10", "2027-01-10", "2027-02-10"]


def test_a_one_off_shows_its_own_date_however_late():
    it = {"starts_at": "2026-10-01T08:00:00+00:00", "status": "scheduled"}
    assert sched.open_occurrences(it, NOW, NOW + timedelta(days=60)) == [datetime(2026, 10, 1, 8, tzinfo=UTC)]


def test_the_list_carries_the_dates_ahead(monkeypatch):
    start = (datetime.now(UTC) - timedelta(days=200)).replace(microsecond=0)
    row = {**_item(start.isoformat(), "daily"), "user_id": "u"}
    out = sched.list_items(_Rows([row]), "u")
    now = datetime.now(UTC)
    assert sum(sched.parse_ts(o) > now for o in out[0]["next_occurrences"]) >= 59
