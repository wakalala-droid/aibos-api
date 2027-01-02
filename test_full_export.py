"""
"Export everything" and the Excel ledger (2 Jan 2027).

What these hold in place: every entry shows its date, nothing recorded is left
behind without the file saying so, one owner never gets a line of another's,
no key or private link leaves in the file, and only the people who may see the
books can take them.

The tables and columns named in full_export.SHEETS were checked against all 50
migrations on a real Postgres when this was written. Offline here, like the
other suites.
"""

import base64
import io
import json
import os
import zipfile
from datetime import date, datetime

import openpyxl
import pytest
from fastapi.testclient import TestClient

import exports
import full_export as fx
import main
import membership


# ── A small stand-in for supabase-py ─────────────────────────────────────────

class _Res:
    def __init__(self, data):
        self.data = data


class _Q:
    def __init__(self, db, table):
        self.db, self.t, self.f, self.o, self.r = db, table, [], [], None

    def select(self, *_a, **_k): return self
    def eq(self, k, v): self.f.append((k, v)); return self
    def order(self, k, desc=False): self.o.append((k, desc)); return self
    def limit(self, n): self.r = (0, n - 1); return self
    def range(self, a, b): self.r = (a, b); return self

    def execute(self):
        self.db.reads.append(self.t)
        if self.t in self.db.broken:
            raise self.db.broken[self.t]
        if self.t not in self.db.rows:
            raise Exception(f"Could not find the table 'public.{self.t}' in the schema cache (PGRST205)")
        rows = [r for r in self.db.rows[self.t] if all(r.get(k) == v for k, v in self.f)]
        for k, desc in reversed(self.o):
            rows = sorted(rows, key=lambda r: str(r.get(k) or ""), reverse=desc)
        a, b = self.r or (0, 999)
        out = [dict(r) for r in rows[a:min(b, a + 999) + 1]]       # PostgREST gives 1,000 at most
        if self.db.after_read:
            self.db.after_read(self.t)
        return _Res(out)


class _Storage:
    def __init__(self): self.files = {}
    def from_(self, _bucket): return self
    def download(self, path): return self.files[path]


class DB:
    def __init__(self, **rows):
        self.rows, self.broken, self.reads, self.after_read, self.storage = rows, {}, [], None, _Storage()

    def table(self, name): return _Q(self, name)


def entry(i, uid="u1", bid="b1", status="confirmed", **payload):
    return {"id": f"{uid}-e{i:05d}", "user_id": uid, "business_id": bid, "event_type": "Sale", "status": status,
            "occurred_at": f"2026-{i % 12 + 1:02d}-{i % 28 + 1:02d}T09:00:00+00:00",
            "recorded_at": "2026-12-30T10:00:00+00:00", "source": "manual", "audit": [], "corrections": {},
            "payload": {"amount": 100 + i, "currency": "ZMW", **payload}}


def books(n=5, **more):
    return DB(**{"profiles": [{"id": "u1", "business_name": "Chanda Shop"}, {"id": "u2", "business_name": "RIVAL"}],
                 "businesses": [{"id": "b1", "owner_id": "u1", "name": "Chanda Shop", "is_default": True},
                                {"id": "b2", "owner_id": "u1", "name": "Chanda Salon"},
                                {"id": "b9", "owner_id": "u2", "name": "RIVAL", "is_default": True}],
                 "business_events": [entry(i) for i in range(n)] + [entry(1, uid="u2", bid="b9", customer="RIVAL")],
                 "business_state": [], **more})


def export(db, tenant="u1", **kw):
    buf = io.BytesIO()
    x = fx.build(db, tenant, buf, **kw)
    z = zipfile.ZipFile(buf)
    assert z.testzip() is None
    return x, z, openpyxl.load_workbook(io.BytesIO(z.read("Your records.xlsx")))


def lines(wb, sheet):
    head, *rows = wb[sheet].iter_rows(values_only=True)
    return [dict(zip(head, r)) for r in rows]


def every_word(z, wb):
    return z.read("READ ME FIRST.txt").decode("utf-8-sig") + " ".join(
        str(c) for ws in wb for r in ws.iter_rows(values_only=True) for c in r)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(fx, "INLINE", True)
    monkeypatch.setattr(fx.time, "sleep", lambda _s: None)
    yield
    for job in fx._JOBS.values():
        fx._drop(job)
    fx._JOBS.clear()


# ── The dates ────────────────────────────────────────────────────────────────

def test_every_line_of_the_ledger_shows_its_date():
    evs = [entry(i) for i in range(40)] + [entry(99, status="void")]
    ws = openpyxl.load_workbook(io.BytesIO(exports.events_xlsx(evs))).active
    assert ws["A1"].value == "Date" and ws.max_row == 41           # the removed one is not in it
    # Room for "02 Jul 2026". Excel's own width is 8.43, which is what hid them.
    assert ws.column_dimensions["A"].width >= 13
    for row in range(2, 42):
        cell = ws.cell(row, 1)
        assert isinstance(cell.value, datetime) and cell.number_format == "DD MMM YYYY"
    days = [ws.cell(r, 1).value for r in range(2, 42)]
    assert days == sorted(days, reverse=True)


def test_the_date_is_the_owners_day_not_londons():
    # 23:30 on 1 July in UTC is 01:30 on 2 July in Lusaka.
    assert exports.as_day("2026-07-01T23:30:00+00:00") == date(2026, 7, 2)
    assert exports.as_day("2026-07-01") == date(2026, 7, 1)
    assert exports.as_when("2026-07-01T23:30:00+00:00") == datetime(2026, 7, 2, 1, 30)


def test_a_date_that_is_not_one_is_shown_as_it_is():
    assert exports.as_day("sometime in July") == "sometime in July"
    assert exports.as_day("0026-07-01") == "0026-07-01"             # Excel cannot hold it as a date
    assert exports.as_day(None) is None


def test_words_from_a_customer_are_never_a_formula():
    evs = [entry(1, customer='=HYPERLINK("http://x","pay")', note="bell\x07 and\nnewline")]
    ws = openpyxl.load_workbook(io.BytesIO(exports.events_xlsx(evs))).active
    row = {ws.cell(1, c).value: ws.cell(2, c) for c in range(1, ws.max_column + 1)}
    assert row["Customer"].data_type == "s" and row["Customer"].value.startswith("=HYPERLINK")
    assert row["Note"].value == "bell and\nnewline"


def test_the_profit_workbook_adds_up():
    ws = openpyxl.load_workbook(io.BytesIO(exports.pnl_xlsx(
        [{"month": "2026-06", "revenue": 1000, "costs": 600}, {"month": "2026-07", "revenue": 2000, "costs": 1400}]))).active
    rows = list(ws.iter_rows(values_only=True))
    assert rows[1] == (datetime(2026, 6, 1), 1000, 600, 400, 40)
    assert rows[-1] == ("TOTAL", 3000, 2000, 1000, 33.3)
    assert exports.pnl_xlsx([]) and exports.events_xlsx([])          # an empty book still opens


# ── Everything, and only theirs ──────────────────────────────────────────────

def test_nothing_is_lost_past_a_thousand_entries():
    _, _, wb = export(books(2345))
    got = lines(wb, "Ledger")
    assert len(got) == 2345 and len({r["Entry ID"] for r in got}) == 2345
    assert all(isinstance(r["Date"], datetime) for r in got)


def test_an_entry_recorded_while_it_runs_does_not_repeat_or_lose_another():
    db = books(1500)
    before = {r["id"] for r in db.rows["business_events"] if r["user_id"] == "u1"}
    def one_more(table):
        if table == "business_events":
            db.after_read = None
            db.rows[table].append({**entry(1), "id": "late", "occurred_at": "2027-01-02T09:00:00+00:00"})
    db.after_read = one_more
    ids = [r["Entry ID"] for r in lines(export(db)[2], "Ledger")]
    assert len(ids) == len(set(ids)) and before <= set(ids)


def test_every_business_is_in_it_and_no_one_elses():
    db = books(3)
    db.rows["business_events"].append(entry(7, bid="b2", customer="Salon client"))
    db.rows["parties"] = [{"id": "p1", "user_id": "u1", "business_id": "b2", "name": "Mary", "phone": "0971"},
                          {"id": "p2", "user_id": "u2", "business_id": "b9", "name": "RIVAL customer"}]
    _, z, wb = export(db)
    assert {r["Business"] for r in lines(wb, "Ledger")} == {"Chanda Shop", "Chanda Salon"}
    assert [r["Name"] for r in lines(wb, "Customers & suppliers")] == ["Mary"]
    assert "RIVAL" not in every_word(z, wb)


def test_removed_and_cleared_entries_are_kept_apart_from_the_ledger():
    db = books(2)
    db.rows["business_events"].append({**entry(5, status="void"), "audit": [
        {"at": "2026-07-03T10:00:00+00:00", "action": "voided", "note": "typed twice"}]})
    db.rows["business_events_archive"] = [{**entry(8), "archive_row_id": 1, "archived_at": "2026-12-20T08:00:00+00:00"}]
    _, _, wb = export(db)
    assert len(lines(wb, "Ledger")) == 2
    gone = lines(wb, "Removed entries")[0]
    assert gone["Why"] == "typed twice" and gone["Removed on"] == datetime(2026, 7, 3, 12, 0)
    assert lines(wb, "Cleared entries")[0]["Cleared on"] == datetime(2026, 12, 20, 10, 0)


def test_keys_and_private_links_stay_behind():
    db = books(1, invoices=[{"id": "i1", "user_id": "u1", "business_id": "b1", "number": "INV-0001", "total": 50,
                             "customer_name": "Chanda", "status": "sent", "issued_at": "2026-07-02T09:00:00+00:00",
                             "lines": [{"description": "Cement", "qty": 2, "unit_price": 25}], "pay_token": "SECRETLINK"}],
               properties=[{"id": "p1", "user_id": "u1", "name": "Lodge", "public_site_token": "SECRETSITE"}],
               payment_accounts=[{"id": "a1", "user_id": "u1", "key_sealed": "SECRETKEY"}])
    db.rows["business_events"][0]["payload"]["webhook_secret"] = "SECRETHOOK"
    _, z, wb = export(db)
    assert "SECRET" not in every_word(z, wb)
    assert "payment_accounts" not in db.reads


def test_what_has_no_column_still_comes_out():
    db = books(1, parties=[{"id": "p1", "user_id": "u1", "name": "Mary", "loyalty_card": "GOLD-7"}])
    assert lines(export(db)[2], "Customers & suppliers")[0]["Other details"] == "loyalty card: GOLD-7"


def test_a_guests_id_number_is_opened_for_the_owner_or_said_to_be_closed(monkeypatch):
    from cryptography.fernet import Fernet
    import field_crypto
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY", Fernet.generate_key().decode())
    db = books(1, guests=[{"id": "g1", "user_id": "u1", "full_name": "Jane", "id_document_number": field_crypto.encrypt("ZN99")}])
    assert lines(export(db)[2], "Guests")[0]["ID number"] == "ZN99"
    monkeypatch.setenv("FIELD_ENCRYPTION_KEY", Fernet.generate_key().decode())       # the key was changed
    x, z, wb = export(db)
    assert lines(wb, "Guests")[0]["ID number"] == "on file, could not be opened"
    assert "Jane" in z.read("READ ME FIRST.txt").decode("utf-8-sig") and x.problems


def test_invoices_and_payslips_come_as_papers_too():
    db = books(1, invoices=[{"id": "i1", "user_id": "u1", "business_id": "b1", "number": "INV-0001", "status": "draft",
                             "customer_name": "A/B Stores", "created_at": "2026-07-02T09:00:00+00:00", "total": 50,
                             "lines": [{"description": "Cement", "qty": 2, "unit_price": 25}], "notes": "pays late"}],
               employees=[{"id": "m1", "user_id": "u1", "business_id": "b1", "name": "Mutale"}],
               payroll_runs=[{"id": "r1", "user_id": "u1", "business_id": "b1", "period": "2026-07", "pay_date": "2026-07-28"}],
               payslips=[{"id": "s1", "user_id": "u1", "run_id": "r1", "employee_id": "m1", "period": "2026-07",
                          "employee_name": "Mutale", "gross": 4500, "net": 4230, "breakdown": {"basic": 4500}}])
    _, z, wb = export(db)
    names = z.namelist()
    assert any(n.startswith("Invoices/INV-0001 A B Stores.") for n in names)
    assert any(n.startswith("Payslips/2026-07/Mutale.") for n in names)
    slip = lines(wb, "Payslips")[0]
    assert slip["Paid on"] == datetime(2026, 7, 28) and slip["Take-home pay"] == 4230
    # The owner's private note is in their workbook and not on the customer's paper.
    assert lines(wb, "Invoices")[0]["Your notes"] == "pays late"
    text = fx.invoice_document(db.rows["invoices"][0], "Chanda Shop")[0]
    assert b"pays late" not in text


def test_uploads_come_back_as_they_were_under_safe_names():
    db = books(1, cabinet_files=[{"id": f"c{i}", "user_id": "u1", "name": n, "file_type": "xlsx"} for i, n in
                                 enumerate(["../../etc/passwd.xlsx", "sales.xlsx", "SALES.xlsx", "gone.xlsx"])])
    for i in range(3):
        db.storage.files[f"u1/c{i}.json"] = json.dumps(
            {"user_id": "u1", "content_b64": base64.b64encode(b"file %d" % i).decode()}).encode()
    x, z, wb = export(db)
    ups = [n for n in z.namelist() if n.startswith("Uploaded files/")]
    assert sorted(ups) == ["Uploaded files/SALES (2).xlsx", "Uploaded files/etc passwd.xlsx", "Uploaded files/sales.xlsx"]
    assert z.read("Uploaded files/sales.xlsx") == b"file 1"
    assert any("gone.xlsx" in p for p in x.problems)
    assert "gone.xlsx" in z.read("READ ME FIRST.txt").decode("utf-8-sig")


def test_uploads_stop_before_the_zip_is_too_big_to_fetch(monkeypatch):
    monkeypatch.setattr(fx, "MAX_UPLOAD_BYTES", 5)
    held = {f"c{i}": {"user_id": "u1", "name": f"f{i}.csv", "content": b"123456"} for i in range(2)}
    x, z, _ = export(books(1, cabinet_files=[]), memory_uploads=held)
    assert len([n for n in z.namelist() if n.startswith("Uploaded files/")]) == 1
    assert any("f1.csv" in p and "too large" in p for p in x.problems)


def test_an_account_with_nothing_in_it_still_gets_a_file():
    _, z, wb = export(DB(profiles=[], businesses=[], business_events=[], business_state=[]))
    assert "READ ME FIRST.txt" in z.namelist() and wb.sheetnames


# ── Never short without saying so ────────────────────────────────────────────

def test_a_table_that_cannot_be_read_fails_the_export_and_leaves_no_file(tmp_path, monkeypatch):
    monkeypatch.setattr(fx.tempfile, "tempdir", str(tmp_path))
    db = books(1)
    db.broken["parties"] = Exception("Server disconnected")
    out = fx.start(lambda: db, "u1")
    assert out["state"] == "failed" and "could not be read" in out["error"]
    assert db.reads.count("parties") == 3                             # it was asked again first
    assert fx._JOBS["u1"].path is None
    assert os.listdir(tmp_path) == []                                 # nor the half-written sheets


@pytest.mark.parametrize("said", ["column parties.nmae does not exist (42703)",
                                  'column "nmae" of relation "parties" does not exist'])
def test_a_wrong_column_is_a_failure_not_an_empty_sheet(said):
    db = books(1)
    db.broken["parties"] = Exception(said)
    with pytest.raises(fx.ExportFailed):
        export(db)


# ── The job ──────────────────────────────────────────────────────────────────

def test_the_file_is_the_owners_and_goes_after_half_an_hour(monkeypatch):
    db = books(1)
    out = fx.start(lambda: db, "u1")
    assert out["state"] == "ready" and out["percent"] == 100 and "path" not in out
    assert out["filename"].startswith("Chanda Shop AI-BOS records ") and out["filename"].endswith(".zip")
    job = fx.finished("u1", out["id"])
    path = job.path
    assert os.path.getsize(path) == out["size"] and os.stat(path).st_mode & 0o077 == 0
    assert fx.finished("u2", out["id"]) is None and fx.finished("u1", "another") is None
    job.ends = fx.time.time() - 1
    assert fx.status("u1") == {"state": "none"} and not os.path.exists(path)


def test_pressing_twice_builds_once_and_again_later_replaces():
    db = books(1)
    job = fx._JOBS["u1"] = fx.Job("u1")
    job.state = "working"
    assert fx.start(lambda: db, "u1")["id"] == job.id and not db.reads
    job.state = "failed"
    first = fx.start(lambda: db, "u1")
    path = fx._JOBS["u1"].path
    assert fx.start(lambda: db, "u1")["id"] != first["id"] and not os.path.exists(path)


# ── Who may take it ──────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    db = books(3)
    monkeypatch.setattr(main, "get_db", lambda: db)
    who = {"role": "owner"}
    main.app.dependency_overrides[membership.require_context] = lambda: membership.Context(
        tenant="u1", actor="u1" if who["role"] == "owner" else "m1", role=who["role"], business_id="b1")
    main.app.dependency_overrides[main.require_user] = lambda: "u1"
    fx_client = TestClient(main.app)
    fx_client.who = who
    yield fx_client
    main.app.dependency_overrides.clear()


BOOKS = ("/export/events.csv", "/export/events.xlsx", "/export/pnl.csv", "/export/pnl.xlsx")


@pytest.mark.parametrize("role,books_ok,all_ok", [("owner", 200, 200), ("accountant", 200, 403), ("staff", 403, 403)])
def test_who_may_export(client, role, books_ok, all_ok):
    client.who["role"] = role
    assert [client.get(p).status_code for p in BOOKS] == [books_ok] * 4
    assert client.post("/export/everything").status_code == all_ok
    assert client.get("/export/everything").status_code == all_ok
    assert client.get("/export/everything/x/file").status_code == (404 if all_ok == 200 else 403)


def test_the_whole_way_through(client):
    made = client.post("/export/everything").json()["export"]
    assert client.get("/export/everything").json()["export"]["id"] == made["id"]
    res = client.get(f"/export/everything/{made['id']}/file")
    assert res.headers["content-type"] == "application/zip" and len(res.content) == made["size"]
    assert made["filename"].replace(" ", "%20") in res.headers["content-disposition"] or \
        made["filename"] in res.headers["content-disposition"]
    assert "Your records.xlsx" in zipfile.ZipFile(io.BytesIO(res.content)).namelist()


def test_no_plan_is_asked_for():
    """The privacy page: "at any time, on any plan, including after you cancel"."""
    import inspect
    for fn in (main.export_events, main.export_events_excel, main.export_pnl, main.export_pnl_excel,
               main.export_everything, main.export_everything_status, main.export_everything_file):
        assert "entitlements" not in inspect.getsource(fn)
    assert "entitlements" not in inspect.getsource(fx)
