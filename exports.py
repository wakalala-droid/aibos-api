"""
AI-BOS — Accountant export pack (audit 2026-07 items #27/#28).

The read-only accountant seat needs to get data OUT: a general-ledger-style
events file and a monthly P&L, both derived from the spine (the source of
record), so a bookkeeper can reconcile in their own tools.

TWO SHAPES OF THE SAME FIGURES.

  • CSV   for accounting software, which reads 2026-07-02 exactly.
  • Excel for a person. A CSV cannot carry a column width, and Excel opens one
    with every column about eight characters wide. A date does not fit in that,
    and Excel shows a date that does not fit as ######## (owner, 2 Jan 2027:
    "the events ledger doesn't show the dates after export"). The date was in
    the file all along. The workbook sets its own widths and holds real dates,
    so every entry shows its day and the column sorts and filters as dates.

Everything an owner has recorded, in one ZIP, is full_export.py; it builds its
workbook with the Book and ledger columns here. Offline-tested in
test_exports.py.
"""

import csv
import io
import re
from datetime import date, datetime, timedelta, timezone

import digital_twin as twin
from digital_twin import cash_direction


def _num(v, d=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def _direction(event_type: str, payload: dict) -> str:
    """Which way the money went, from the twin fold's own cash rule
    (digital_twin.cash_direction).

    A sale on credit moved no cash: it is money the customer owes, and it
    becomes money in when the customer pays (a CustomerPayment row). Exported
    as "in" as well, the ledger showed every credit sale's cash twice. It now
    reads "receivable"; a credit purchase reads "payable"."""
    direction = cash_direction(event_type, payload)
    if direction:
        return direction
    on_credit = str((payload or {}).get("payment_method", "")).lower() == "credit"
    if on_credit and event_type == "Sale":
        return "receivable"
    if on_credit and event_type in ("Purchase", "InventoryReceipt"):
        return "payable"
    return ""


def _cell(value) -> str:
    """Text an accountant's spreadsheet will show as text. A cell starting with
    = + - @ is run as a FORMULA by Excel, and notes, customer and supplier names
    arrive from staff, WhatsApp and website forms."""
    text = str(value or "").replace("\n", " ")
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def events_csv(events: list) -> str:
    """Confirmed + pending events as a ledger CSV, newest first. One row per
    event with the party/category/note flattened out of the payload."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Type", "Status", "Amount", "Direction", "Customer",
                "Supplier", "Category", "Payment method", "Note", "Event ID"])
    rows = sorted(events or [], key=lambda e: str(e.get("occurred_at") or ""), reverse=True)
    for e in rows:
        if e.get("status") == "void":
            continue
        p = e.get("payload") or {}
        et = e.get("event_type")
        w.writerow([
            twin.day_key(e.get("occurred_at")), et, e.get("status"),
            f"{_num(p.get('amount')):.2f}", _direction(et, p),
            _cell(p.get("customer")), _cell(p.get("supplier")), _cell(p.get("category")),
            _cell(p.get("payment_method")), _cell(p.get("note")),
            e.get("id") or "",
        ])
    return buf.getvalue()


def pnl_csv(monthly: list) -> str:
    """Monthly P&L CSV from the twin's monthly[] — revenue, costs, profit, margin."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Month", "Revenue", "Costs", "Profit", "Margin %"])
    tot_r = tot_c = 0.0
    for m in monthly or []:
        r, c = _num(m.get("revenue")), _num(m.get("costs"))
        tot_r += r
        tot_c += c
        profit = r - c
        w.writerow([m.get("month"), f"{r:.2f}", f"{c:.2f}", f"{profit:.2f}",
                    f"{(profit / r * 100) if r else 0:.1f}"])
    tp = tot_r - tot_c
    w.writerow(["TOTAL", f"{tot_r:.2f}", f"{tot_c:.2f}", f"{tp:.2f}",
                f"{(tp / tot_r * 100) if tot_r else 0:.1f}"])
    return buf.getvalue()


# ══════════════════════════════════════════════════════════════════════════════
# The same figures as an Excel workbook
# ══════════════════════════════════════════════════════════════════════════════

_LUSAKA = timezone(timedelta(hours=2))
_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")     # characters an .xlsx may not hold
_CELL_MAX = 32_767                                            # Excel's own limit for one cell
_CUT = " [cut here: too long for one Excel cell]"

# kind -> (column width, number format). The month is written out, so 2 July is
# never read as 7 February, and every width has room for what it holds.
KINDS = {
    "day":   (14, "DD MMM YYYY"),
    "when":  (20, "DD MMM YYYY HH:MM"),
    "month": (12, "MMM YYYY"),
    "money": (15, "#,##0.00"),
    "num":   (12, "#,##0.##"),
    "text":  (22, None),
    "long":  (46, None),
}


def as_day(value):
    """The owner's calendar day as a real date; the text as it came when it is
    not one, so an odd date is shown and never lost."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        value = value.isoformat()
    elif isinstance(value, date):
        return value
    try:
        day = date.fromisoformat(twin.day_key(value))
        return day if day.year >= 1900 else str(value)        # Excel has no dates before 1900
    except ValueError:
        return str(value)


def as_when(value):
    """The day and the time in Lusaka. A value with no time on it is a day."""
    if value in (None, ""):
        return None
    text = value.isoformat() if isinstance(value, (date, datetime)) else str(value)
    if len(text) < 16:
        return as_day(text)
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when = when.astimezone(_LUSAKA).replace(tzinfo=None, microsecond=0)
    return when if when.year >= 1900 else text


def as_month(value):
    """'2026-07' as the first of that month."""
    try:
        return date.fromisoformat(f"{str(value or '')[:7]}-01")
    except ValueError:
        return str(value) if value else None


def as_number(value):
    """A number as a number. Words stay words: a price typed as "ask" must not
    come back as 0."""
    if value in (None, "") or isinstance(value, bool):
        return None if value in (None, "") else ("Yes" if value else "No")
    try:
        out = float(value)
    except (TypeError, ValueError):
        return str(value)
    return out if out == out and abs(out) != float("inf") else str(value)


_MAKE = {"day": as_day, "when": as_when, "month": as_month, "money": as_number, "num": as_number}


class Book:
    """An .xlsx written a row at a time, so a shop with years of entries does
    not have to fit in the server's memory as a grid of cells."""

    def __init__(self, title: str):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        self.wb = Workbook(write_only=True)
        self.wb.properties.title = title
        self.wb.properties.creator = "AI-BOS"
        self.head = {"font": Font(name="Calibri", bold=True, color="1C1917", size=11),
                     "fill": PatternFill("solid", fgColor="EEF2F7"),
                     "border": Border(bottom=Side(style="thin", color="94A3B8")),
                     "alignment": Alignment(vertical="center")}
        self.bold = Font(name="Calibri", bold=True, size=11)
        self.left = Alignment(horizontal="left")               # a date, clear of the words after it
        self.sheets: list = []

    def sheet(self, title: str, columns) -> "Sheet":
        """`columns`: (heading, kind) each. The sheet is made when its first row
        is written, so a workbook has no empty ones."""
        return Sheet(self, title, tuple(columns))

    def save(self, target) -> None:
        if not self.wb.worksheets:                             # a workbook must have a sheet
            self.sheet("Nothing yet", (("Nothing has been recorded yet", "long"),)).open()
        for sheet in self.sheets:
            sheet.finish()
        self.wb.save(target)

    def discard(self) -> None:
        """Drop a workbook that will not be saved. openpyxl keeps each sheet in
        a temporary file until then, and what is in it is private."""
        for ws in self.wb.worksheets:
            try:
                if not ws.closed:
                    ws.close()
                ws._writer.cleanup()
            except Exception:  # noqa: BLE001 — already gone
                pass


class Sheet:
    def __init__(self, book: Book, title: str, columns: tuple):
        self.book, self.title, self.columns = book, title, columns
        self.ws, self.rows = None, 0

    def open(self) -> None:
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.utils import get_column_letter
        ws = self.ws = self.book.wb.create_sheet(self.title[:31])
        ws.freeze_panes = "A2"
        ws.row_dimensions[1].height = 22
        heads = []
        for i, (heading, kind) in enumerate(self.columns, start=1):
            ws.column_dimensions[get_column_letter(i)].width = max(KINDS[kind][0], len(heading) + 4)
            cell = WriteOnlyCell(ws, value=heading)
            for k, v in self.book.head.items():
                setattr(cell, k, v)
            heads.append(cell)
        ws.append(heads)
        self.book.sheets.append(self)

    def add(self, values, bold: bool = False) -> None:
        from openpyxl.cell import WriteOnlyCell
        if self.ws is None:
            self.open()
        row = []
        for (_, kind), value in zip(self.columns, values):
            value = _MAKE[kind](value) if kind in _MAKE else (None if value in (None, "") else str(value))
            text = isinstance(value, str)
            if text:
                value = _ILLEGAL.sub("", value)
                if len(value) > _CELL_MAX:
                    value = value[:_CELL_MAX - len(_CUT)] + _CUT
            # Plain words need no cell of their own, and making one for each is
            # most of the time a large file takes.
            if value is not None and (bold or not text or value[:1] == "="):
                cell = WriteOnlyCell(self.ws, value=value)
                if text:
                    cell.data_type = "s"                       # words, never a formula
                else:
                    cell.number_format = KINDS[kind][1]
                    if isinstance(value, date):
                        cell.alignment = self.book.left
                if bold:
                    cell.font = self.book.bold
                value = cell
            row.append(value)
        self.ws.append(row)
        self.rows += 1

    def finish(self) -> None:
        from openpyxl.utils import get_column_letter
        if self.rows:
            self.ws.auto_filter.ref = f"A1:{get_column_letter(len(self.columns))}{self.rows + 1}"


# ── Details in words ─────────────────────────────────────────────────────────

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}.*)?$")
# Never in an export: a link or key that lets whoever holds the file act as the
# business. Matched on the name, so a column added later is covered too.
_SECRET = re.compile(r"(token|secret|password|api_key|public_key|private_key|p256dh|cipher)", re.I)
# Working marks that mean nothing outside AI-BOS.
_INTERNAL = {"id", "user_id", "updated_at", "schema_version", "normalized_key", "dedupe_key",
             "fingerprint", "client_ref", "client_id", "external_uid"}


def _blank(value) -> bool:
    return value is None or value is False or (isinstance(value, (str, list, dict, tuple)) and not value)


def _private(key, value) -> bool:
    return key in _INTERNAL or bool(_SECRET.search(str(key))) or bool(
        str(key).endswith(("_id", "_by")) and _UUID.match(str(value or "")))


def in_words(value) -> str:
    """Any stored value as something a person can read."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, dict):
        return "; ".join(f"{str(k).replace('_', ' ')}: {in_words(v)}" for k, v in value.items()
                         if not _blank(v) and not _private(k, v))
    if isinstance(value, (list, tuple)):
        parts = [in_words(v) for v in value if not _blank(v)]
        return (" | " if any(isinstance(v, (dict, list)) for v in value) else ", ").join(p for p in parts if p)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value if value is not None else "")
    if _STAMP.match(text):
        when = as_when(text)
        if isinstance(when, datetime):
            return when.strftime("%d %b %Y %H:%M")
        if isinstance(when, date):
            return when.strftime("%d %b %Y")
    return text


def leftovers(row: dict, shown) -> str:
    """Everything in a record that has no column of its own. What AI-BOS starts
    keeping tomorrow then turns up in the export without anyone remembering to
    add it."""
    return in_words({k: v for k, v in (row or {}).items() if k not in shown})


# ── The ledger ───────────────────────────────────────────────────────────────

_IN_COLUMNS = {"amount", "currency", "customer", "supplier", "category", "payment_method",
               "item", "quantity", "note"}

LEDGER = (("Date", "day"), ("Type", "text"), ("Status", "text"), ("Amount", "money"),
          ("Currency", "text"), ("Direction", "text"), ("Customer", "text"), ("Supplier", "text"),
          ("Category", "text"), ("Payment method", "text"), ("Item", "text"), ("Quantity", "num"),
          ("Note", "long"), ("Other details", "long"), ("Recorded on", "when"),
          ("Recorded from", "text"), ("Entry ID", "text"))


def type_words(event_type) -> str:
    """'CustomerPayment' as 'Customer payment'."""
    return re.sub(r"(?<=[a-z])([A-Z])", lambda m: " " + m.group(1).lower(), str(event_type or ""))


def ledger_row(e: dict) -> list:
    """One entry in the order of LEDGER."""
    p = e.get("payload") or {}
    et = e.get("event_type")
    return [e.get("occurred_at"), type_words(et), e.get("status"), p.get("amount"), p.get("currency"),
            _direction(et, p), in_words(p.get("customer")), in_words(p.get("supplier")),
            in_words(p.get("category")), in_words(p.get("payment_method")), in_words(p.get("item")),
            p.get("quantity"), in_words(p.get("note")), leftovers(p, _IN_COLUMNS),
            e.get("recorded_at") or e.get("created_at"), e.get("source"), e.get("id")]


def events_xlsx(events: list, title: str = "Events ledger") -> bytes:
    """The ledger as a workbook: the same entries as events_csv, newest first,
    each with its date showing."""
    book = Book(title)
    sheet = book.sheet("Ledger", LEDGER)
    for e in sorted(events or [], key=lambda e: str(e.get("occurred_at") or ""), reverse=True):
        if e.get("status") != "void":
            sheet.add(ledger_row(e))
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


PNL = (("Month", "month"), ("Revenue", "money"), ("Costs", "money"), ("Profit", "money"), ("Margin %", "num"))


def pnl_rows(monthly: list) -> list:
    """(values in the order of PNL, is it the total?) for each month, then the total."""
    out, tot_r, tot_c = [], 0.0, 0.0

    def row(label, r, c):
        return [label, round(r, 2), round(c, 2), round(r - c, 2), round((r - c) / r * 100, 1) if r else 0]
    for m in monthly or []:
        r, c = _num(m.get("revenue")), _num(m.get("costs"))
        tot_r, tot_c = tot_r + r, tot_c + c
        out.append((row(m.get("month"), r, c), False))
    if out:
        out.append((row("TOTAL", tot_r, tot_c), True))
    return out


def pnl_xlsx(monthly: list, title: str = "Monthly profit and loss") -> bytes:
    book = Book(title)
    sheet = book.sheet("Monthly P&L", PNL)
    for values, total in pnl_rows(monthly):
        sheet.add(values, bold=total)
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()
