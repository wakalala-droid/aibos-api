"""
One booking, received twice (2 January 2027).

Chrome and Edge send a POST a second time by themselves when a connection they
have already used drops before any answer arrives. No website can stop that.
The second copy used to meet the dates its own first copy was holding, so the
guest read "those dates have just been taken" while AI-BOS held them for that
same guest. Pinned here:

  * the same send arriving again is answered with the booking it already made:
    one booking, one guest, one alert to the owner, one email to the guest;
  * other dates, another email, another unit or no reference at all behave as
    they always did and never see the first guest's pay link;
  * two copies at the same moment make one booking, because both carry the same
    id and the database keeps one row per id;
  * none of it needs a migration.
"""

import threading

import hospitality
import main
from test_website_checkout import OWNER, SITE, _book, _connect, _live, site  # noqa: F401 (site is the fixture)

TAKEN = "Those dates have just been taken. Please choose different dates."


def _send(site, **over):
    """The website's booking form, whatever the answer is."""
    body = {"slug": "mandela", "from": "2026-12-01", "to": "2026-12-04", "guests": 2,
            "firstName": "Grace", "lastName": "Phiri", "email": "grace@example.com",
            "phone": "0977000000", "payment": "mobile-money", "totalZmw": 6000,
            "reference": "DA-2612-ABC123", **over}
    return site.client.post(f"/public/stay/{SITE}/booking-request", json=body)


def _alerts(monkeypatch):
    seen = []
    monkeypatch.setattr(main.notify, "booking_received",
                        lambda db, owner, result: seen.append(result.get("booking_id")))
    return seen


def _one_row_per_id(db, before_insert=None):
    """Give the fake database the rule the real one has: no two rows of a table
    share an id. `before_insert(table)` runs just before each row is written."""
    lock, plain = threading.Lock(), db.table

    def table(name):
        t = plain(name)
        make = t.insert

        def insert(row):
            q = make(row)
            write = q.execute

            def execute():
                if before_insert:
                    before_insert(name)
                with lock:
                    if row.get("id") and any(r["id"] == row["id"] for r in db.rows.get(name, [])):
                        raise Exception("23505 duplicate key value violates unique "
                                        f'constraint "{name}_pkey"')
                    return write()
            q.execute = execute
            return q
        t.insert = insert
        return t
    db.table = table


# ── The same send again ───────────────────────────────────────────────────────

def test_a_repeat_is_answered_with_the_booking_it_already_made(site, monkeypatch):
    alerts = _alerts(monkeypatch)
    first = _book(site)
    again = _send(site)

    assert again.status_code == 200, again.text
    again = again.json()
    for key in ("booking_id", "reference", "status", "pay_token", "unit", "check_in", "check_out"):
        assert again[key] == first[key], key
    assert first["pay_token"] and set(again) == set(first)      # nothing of ours leaks out

    assert len(site.db.rows["bookings"]) == 1 and len(site.db.rows["guests"]) == 1
    assert alerts == [first["booking_id"]]                       # the owner heard once
    assert [kind for kind, _ in site.mailed] == ["received"]     # and so did the guest


def test_a_repeat_says_whether_the_guest_was_really_emailed(site):
    _book(site)
    assert _send(site).json()["guest_emailed"] is False
    site.db.rows["bookings"][0]["guest_emails"] = {"received": "2026-11-01T09:00:00+00:00"}
    assert _send(site).json()["guest_emailed"] is True


def test_a_repeat_written_a_little_differently_is_still_the_same_guest(site):
    first = _book(site)
    again = _send(site, email="  Grace@Example.COM ", reference=" DA-2612-ABC123 ")
    assert again.status_code == 200 and again.json()["booking_id"] == first["booking_id"]


def test_a_repeat_after_the_guest_paid_changes_nothing(site):
    _connect(site)
    first = _book(site)
    token = first["pay_token"]
    ref = site.client.post(f"/pay/stay/{token}/initiate",
                           json={"network": "airtel", "payer_phone": "0971111111"}).json()["reference"]
    site.lenco.pays(ref, 6000, kind="mobile-money")
    site.client.get(f"/pay/stay/{token}/status/{ref}")

    again = _send(site).json()
    assert (again["booking_id"], again["status"]) == (first["booking_id"], "confirmed")
    assert len(site.db.rows["bookings"]) == 1
    assert len(_live(site.db, "Sale")) == 1 and len(_live(site.db, "CustomerPayment")) == 1


# ── Anything else is not a repeat ─────────────────────────────────────────────

def test_the_same_reference_with_other_dates_is_its_own_request(site, monkeypatch):
    alerts = _alerts(monkeypatch)
    first = _book(site)

    # Dates that run into the first stay are refused, as they always were.
    clash = _send(site, **{"from": "2026-12-02", "to": "2026-12-05"})
    assert clash.status_code == 409 and clash.json() == {"detail": TAKEN}

    # Free dates are a new booking with a link of its own.
    other = _send(site, **{"from": "2026-12-10", "to": "2026-12-13"}).json()
    assert other["booking_id"] != first["booking_id"] and other["pay_token"] != first["pay_token"]
    assert len(site.db.rows["bookings"]) == 2 and len(alerts) == 2


def test_the_same_reference_with_another_email_is_refused_and_sees_no_link(site, monkeypatch):
    alerts = _alerts(monkeypatch)
    first = _book(site)
    res = _send(site, email="someone@example.com")
    assert res.status_code == 409 and res.json() == {"detail": TAKEN}
    assert first["pay_token"] not in res.text and first["booking_id"] not in res.text
    assert len(site.db.rows["bookings"]) == 1 and len(alerts) == 1


def test_the_same_reference_for_another_unit_is_its_own_request(site):
    site.db.rows["units"].append({**site.db.rows["units"][0], "id": "u2", "unit_name": "Mulima",
                                  "public_slug": "mulima"})
    first = _book(site)
    other = _send(site, slug="mulima")
    assert other.status_code == 200 and other.json()["booking_id"] != first["booking_id"]
    assert other.json()["pay_token"] != first["pay_token"]


def test_without_a_reference_nothing_counts_as_a_repeat(site):
    for blank in ("", "   ", None):
        site.db.rows["bookings"].clear()
        first = _book(site, reference=blank)
        res = _send(site, reference=blank)
        assert res.status_code == 409 and res.json() == {"detail": TAKEN}
        assert first["pay_token"] not in res.text
        assert len(site.db.rows["bookings"]) == 1


def test_a_booking_the_owner_typed_in_is_never_handed_to_the_website(site):
    _book(site)
    site.db.rows["bookings"][0]["source"] = "direct"
    assert _send(site).status_code == 409


# ── Two copies at once ────────────────────────────────────────────────────────

def _both_at_once(site):
    answers = [None, None]

    def go(i):
        answers[i] = _send(site)
    threads = [threading.Thread(target=go, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return answers


def test_two_copies_at_the_same_moment_make_one_booking(site, monkeypatch):
    """Both have looked, both found the dates free and both are about to write.
    Nobody goes until the other is there, so the check cannot save them: only
    the database can."""
    alerts = _alerts(monkeypatch)
    gates = {"guests": threading.Barrier(2), "bookings": threading.Barrier(2)}
    met = []

    def wait_for_the_other(table):
        if table in gates:
            gates[table].wait(10)
            met.append(table)
    _one_row_per_id(site.db, wait_for_the_other)

    one, two = _both_at_once(site)
    assert sorted(met) == ["bookings", "bookings", "guests", "guests"]      # they really did meet
    assert (one.status_code, two.status_code) == (200, 200), (one.text, two.text)
    one, two = one.json(), two.json()
    assert one["booking_id"] == two["booking_id"]
    assert one["pay_token"] and one["pay_token"] == two["pay_token"]

    assert len(site.db.rows["bookings"]) == 1 and len(site.db.rows["guests"]) == 1
    assert site.db.rows["bookings"][0]["guest_id"] == site.db.rows["guests"][0]["id"]
    assert alerts == [one["booking_id"]] and [k for k, _ in site.mailed] == ["received"]


def test_two_different_guests_at_the_same_moment_are_not_taken_for_one(site):
    """The id only joins copies of ONE send. Two people are two ids, and neither
    is ever handed the other's booking."""
    _one_row_per_id(site.db)
    first = _book(site)
    other = _send(site, email="someone@example.com", reference="DA-2612-XYZ789")
    assert other.status_code == 409 and first["pay_token"] not in other.text


def test_a_copy_that_looked_just_before_the_first_was_saved(site, monkeypatch):
    """The second copy finds no booking, and the first is saved before it checks
    the dates. It meets its own dates, so it looks once more."""
    alerts = _alerts(monkeypatch)
    first = _book(site)
    real, looks = hospitality._same_request, []

    def late(*a, **k):
        looks.append(1)
        return None if len(looks) == 1 else real(*a, **k)
    monkeypatch.setattr(hospitality, "_same_request", late)

    again = _send(site)
    assert again.status_code == 200 and len(looks) == 2
    assert again.json()["pay_token"] == first["pay_token"]
    assert len(site.db.rows["bookings"]) == 1 and len(alerts) == 1


def test_a_stay_the_owner_moved_does_not_block_its_old_dates(site):
    """The owner moved the stay, so the first request no longer matches. Its id
    is still taken, and that must not turn into an error for the guest."""
    _one_row_per_id(site.db)
    first = _book(site)
    site.db.rows["bookings"][0].update(check_in="2026-12-20", check_out="2026-12-23")
    res = _send(site)
    assert res.status_code == 200, res.text
    assert res.json()["booking_id"] != first["booking_id"]
    assert res.json()["pay_token"] != first["pay_token"]


# ── When something underneath is missing or down ──────────────────────────────

def test_before_migration_0035_the_request_keeps_every_detail(site):
    """The pay link is saved with the booking now. A database with nowhere to
    keep it loses the link and nothing else."""
    site.db.missing_columns.add(("bookings", "pay_token"))
    first = _book(site)
    row = site.db.rows["bookings"][0]
    assert first["pay_token"] is None and "pay_token" not in row
    assert (row["reference"], row["guest_email"], row["source"]) == (
        "DA-2612-ABC123", "grace@example.com", "website")
    again = _send(site).json()
    assert again["booking_id"] == first["booking_id"] and again["pay_token"] is None


def test_a_lookup_that_fails_never_gives_the_dates_away_twice(site, monkeypatch):
    first = _book(site)
    plain = site.db.table

    def table(name):
        t = plain(name)
        if name == "bookings":
            select = t.select

            def broken(*cols, **k):
                if cols == ("*",):
                    raise Exception("connection reset by peer")
                return select(*cols, **k)
            t.select = broken
        return t
    monkeypatch.setattr(site.db, "table", table)
    res = _send(site)
    assert res.status_code == 409 and first["pay_token"] not in res.text
    assert len(site.db.rows["bookings"]) == 1


def test_the_owner_cannot_choose_a_bookings_id_or_pay_link(site):
    """Those two come from the website route only, never out of a request body."""
    made = hospitality.create_booking(site.db, OWNER, {
        "unit_id": "u1", "check_in": "2026-12-01", "check_out": "2026-12-04",
        "id": "chosen", "pay_token": "chosen-by-the-caller"})
    assert made["id"] != "chosen" and "pay_token" not in made
