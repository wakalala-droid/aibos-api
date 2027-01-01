"""
AI-BOS — Ingestion (Evolution Initiative 7).

A modular layer that turns non-conversational inputs (Excel rows, QR payloads, and
later receipt images / PDFs) into proposed Business Events, all converging on the
one Nervous-System pipeline (nervous_system.ingest_batch). The directive requires
the architecture to "allow additional scanners to be added later" — so parsers are
registered against a small interface and the rest of the system never changes.

Implemented now (pure, no external services, fully testable):
  • QR payload parser            — parse_qr()
  • Excel mapping + row→event    — excel_suggest_mapping(), rows_to_events()

Designed-for, deferred (need a vision model — see VISION ADAPTER seam):
  • Receipt-image OCR parser, PDF-invoice parser. They will produce the same
    proposal dict shape and feed the same ingest path; nothing else changes.
"""

import re
import json
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, parse_qs
from typing import Callable

import pandas as pd

import sheetscan
import nervous_system as nervous
from nervous_system import EventIn

log = logging.getLogger("aibos.ingestion")

EVENT_TYPES = nervous.EVENT_TYPES


# ══════════════════════════════════════════════════════════════════════════════
# Parser registry — the extension seam (Initiative 7 / Initiative 10)
# ══════════════════════════════════════════════════════════════════════════════
# A parser takes a raw input and returns a "proposal" dict:
#   { event_type, payload, confidence, reasoning, source }
# Register new formats here without touching routes or the pipeline.
_PARSERS: dict[str, Callable] = {}


def register_parser(name: str, fn: Callable) -> None:
    _PARSERS[name] = fn


def available_parsers() -> list[str]:
    return sorted(_PARSERS)


# ══════════════════════════════════════════════════════════════════════════════
# QR receipt parser (Initiative 7) — pure, no deps
# ══════════════════════════════════════════════════════════════════════════════
# Handles the common shapes a scanned receipt QR decodes to: a URL with query
# params, a JSON object, or key=value lines. Extensible per-format (e.g. a stricter
# ZRA Smart-Invoice layout) by adding fields to _QR_FIELD_ALIASES.

_QR_FIELD_ALIASES = {
    "amount":   ("amount", "total", "grandtotal", "totalamount", "amt", "ta"),
    "tax":      ("tax", "vat", "taxamount", "tt"),
    "date":     ("date", "datetime", "time", "invoicedate", "dt"),
    "supplier": ("supplier", "seller", "merchant", "vendor", "tpin", "tin", "bhfid", "company"),
    "invoice":  ("invoice", "invoiceno", "invoicenumber", "invcno", "receiptno", "rcptno", "ref", "fiscalcode"),
    # What a ZRA Smart Invoice carries besides the sale: the seller's TPIN, the
    # signature ZRA gave the invoice, the VSDC that issued it, its Mark ID.
    "tpin":      ("tpin", "sellertpin", "suppliertpin", "tin"),
    "signature": ("rcptsign", "receiptsignature", "signature", "sign"),
    "sdc":       ("sdcid", "sdc"),
    "internal":  ("intrldata", "internaldata"),
    "mark":      ("markid", "mark"),
}

# A Zambian TPIN is ten digits.
TPIN = re.compile(r"\d{10}")


def zra_receipt_link(payload: str) -> dict | None:
    """The ZRA Smart Invoice QR: a link to the receipt on ZRA's portal whose
    Data is the seller's TPIN (10 digits), its branch (3 digits) and the
    receipt signature ZRA gave the invoice, run together. It carries no total
    and no VAT: those are read from the receipt or typed by the owner.
    None when the QR is not that link."""
    s = (payload or "").strip()
    if not s.lower().startswith(("http://", "https://")):
        return None
    u = urlparse(s)
    host = (u.hostname or "").lower()
    if not (host == "zra.org.zm" or host.endswith(".zra.org.zm")):
        return None
    data = next((v[0] for k, v in parse_qs(u.query).items() if k.lower() == "data" and v), "")
    data = re.sub(r"\s+", "", data)
    m = re.fullmatch(r"(\d{10})(\d{3})([A-Za-z0-9]{8,})", data)
    if not m:
        return None
    return {"tpin": m.group(1), "branch": m.group(2), "signature": m.group(3).upper(), "url": s[:300]}


def _qr_to_dict(payload: str) -> dict:
    s = (payload or "").strip()
    if not s:
        return {}
    # URL → query params (+ path tail as a possible invoice id)
    if s.lower().startswith(("http://", "https://")):
        u = urlparse(s)
        flat = {k.lower(): v[0] for k, v in parse_qs(u.query).items() if v}
        return flat
    # JSON object
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            return {str(k).lower(): v for k, v in obj.items()}
        except Exception:  # noqa: BLE001
            pass
    # key=value separated by &, ; , newline, or pipe
    out: dict = {}
    for part in re.split(r"[&;\n|]", s):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip().lower()] = v.strip()
    return out


# A negative figure in a column of money is money going back the other way.
# Which way depends on what the column was: a negative sale is a refund to the
# customer, a negative expense is money back from the supplier.
_REVERSAL_DIRECTION = {
    "Sale": "to_customer", "CustomerPayment": "to_customer",
    "Purchase": "from_supplier", "Expense": "from_supplier", "SupplierPayment": "from_supplier",
    "InventoryReceipt": "from_supplier", "AssetPurchase": "from_supplier",
}


def _amount_and_sign(v) -> tuple[float | None, bool]:
    """A cell's amount and whether it was written as negative: -200, (200),
    K-200 or -K200. _coerce_amount alone kept only the size, so a refund line
    in a sales sheet came in as a sale of the same amount."""
    if v is None or isinstance(v, bool):
        return None, False
    if isinstance(v, (int, float)):
        if v != v or v in (float("inf"), float("-inf")):
            return None, False
        return abs(float(v)), float(v) < 0
    text = str(v).strip()
    n = sheetscan.to_number(text)
    if n is not None:
        return abs(n), n < 0
    amount = _coerce_amount(text)
    return amount, amount is not None and (text.startswith("-") or text.startswith("−"))


def _coerce_amount(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    # A number cell arrives as a number. Read through the text pattern below,
    # 1e-05 or 2.5e+16 lost its exponent and became 1 and 2.5.
    if isinstance(v, (int, float)):
        return abs(float(v)) if v == v and v not in (float("inf"), float("-inf")) else None
    m = re.search(r"-?\d[\d,]*\.?\d*", str(v))
    if not m:
        return None
    try:
        return abs(float(sheetscan._decimal_point(m.group(0))))
    except ValueError:
        return None


def parse_qr(payload: str, currency: str = "ZMW") -> dict:
    """Decoded QR string → a proposed Purchase event (a receipt is money out).

    A ZRA Smart Invoice is marked as one (smart_invoice, supplier_tpin, and
    the receipt signature or invoice number), so its VAT counts as VAT the
    business can claim (books_views.vat_claim)."""
    link = zra_receipt_link(payload)
    if link:
        return {
            "event_type": "Purchase",
            "payload": {"currency": currency, "smart_invoice": True, "supplier_tpin": link["tpin"],
                        "zra_branch": link["branch"], "zra_signature": link["signature"],
                        "zra_verify_url": link["url"], "external_ref": link["signature"][:80],
                        "note": "Scanned ZRA Smart Invoice (QR)"},
            "occurred_at": None,
            "confidence": 0.5,
            "reasoning": (f"A ZRA Smart Invoice from TPIN {link['tpin']}. Its QR code holds no total "
                          "or VAT: add the total and the VAT from the invoice."),
            "source": "qr",
        }

    flat = _qr_to_dict(payload)
    found: dict = {}
    for field, aliases in _QR_FIELD_ALIASES.items():
        for a in aliases:
            if a in flat:
                found[field] = flat[a]
                break

    payload_out: dict = {"currency": currency}
    amt = _coerce_amount(found.get("amount"))
    if amt is not None:
        payload_out["amount"] = amt
    if found.get("tax") is not None:
        tax = _coerce_amount(found["tax"])
        if tax is not None:
            payload_out["tax"] = tax
    if found.get("supplier"):
        payload_out["supplier"] = str(found["supplier"])[:120]
    if found.get("invoice"):
        payload_out["invoice_ref"] = str(found["invoice"])[:80]
        payload_out["external_ref"] = str(found["invoice"])[:80]  # dedupe re-scans
    payload_out["note"] = "Scanned receipt (QR)"

    # A Smart Invoice in another layout: the seller's TPIN, something that
    # names the invoice, and a mark that ZRA issued it (its portal, the
    # signature, the VSDC, the internal data or the Mark ID).
    tpin = re.sub(r"\D", "", str(found.get("tpin") or ""))
    host = (urlparse(payload.strip()).hostname or "").lower() if payload else ""
    from_zra = host == "zra.org.zm" or host.endswith(".zra.org.zm")
    signature = re.sub(r"\s+", "", str(found.get("signature") or "")).upper()[:120]
    if TPIN.fullmatch(tpin) and (signature or found.get("invoice")) and (
            from_zra or signature or found.get("sdc") or found.get("internal") or found.get("mark")):
        payload_out.update({"smart_invoice": True, "supplier_tpin": tpin})
        if signature:
            payload_out["zra_signature"] = signature
        if found.get("sdc"):
            payload_out["zra_sdc_id"] = str(found["sdc"])[:40]
        if found.get("mark"):
            payload_out["zra_mark_id"] = str(found["mark"])[:80]
        payload_out["note"] = "Scanned ZRA Smart Invoice (QR)"

    occurred = _parse_date(found.get("date")) if found.get("date") else None
    # Confidence scales with how much we recognised; amount is the keystone.
    signals = sum(1 for k in ("amount", "supplier", "invoice", "date") if found.get(k))
    confidence = 0.0 if amt is None else min(0.5 + 0.15 * signals, 0.95)

    return {
        "event_type": "Purchase",
        "payload": payload_out,
        "occurred_at": occurred,
        "confidence": round(confidence, 2),
        "reasoning": f"Parsed {signals} field(s) from QR payload.",
        "source": "qr",
    }


register_parser("qr", parse_qr)


# ══════════════════════════════════════════════════════════════════════════════
# Excel → events (Initiatives 2 + 3 + 4) — intelligent mapping + partial import
# ══════════════════════════════════════════════════════════════════════════════

# Spreadsheet header → event field, by fuzzy substring (Adapt to the user's sheet,
# never require a rigid format — Directive Initiative 2).
_COL_HINTS = {
    "date":         ("date", "day", "when", "period", "month", "time"),
    "type":         ("type", "category type", "transaction", "kind", "activity"),
    "description":  ("description", "details", "narration", "memo", "note", "item", "product", "particulars"),
    "counterparty": ("customer", "client", "supplier", "vendor", "payee", "name", "who"),
    "category":     ("category", "account", "class", "group", "expense type"),
}

# Free-text in a 'type' column → canonical EventType.
_TYPE_SYNONYMS = [
    (("sale", "sold", "sales", "income", "revenue"), "Sale"),
    (("purchase", "bought", "buy", "stock", "goods", "inventory in"), "Purchase"),
    (("salary", "wage", "payroll", "wages"), "Salary"),
    (("tax", "vat", "paye", "zra"), "TaxPayment"),
    (("loan",), "Loan"),
    (("refund",), "Refund"),
    (("transfer",), "Transfer"),
    (("supplier payment", "pay supplier", "creditor"), "SupplierPayment"),
    (("customer payment", "receipt", "debtor", "collected"), "CustomerPayment"),
    (("asset", "equipment", "machine"), "AssetPurchase"),
    (("expense", "rent", "fuel", "utilit", "bill", "cost", "transport", "packaging"), "Expense"),
]


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", " ", str(s).lower()).strip()


# Words that signal money IN vs OUT — used to (a) rank the amount column and
# (b) infer the right default event type so a "Revenue" column is never imported
# as an Expense (and vice-versa).
_INCOME_WORDS  = ("revenue", "sales", "income", "turnover", "takings", "receipt")
_EXPENSE_WORDS = ("expense", "cost", "spend", "outflow", "purchase", "payment")

# Amount-column preference, most-specific first: an explicit amount/total/net
# column beats an income column, which beats an expense column, which beats a
# bare currency-tagged number. Stops a monthly-summary sheet
# (Month | Revenue | Expenses | Profit) from grabbing whichever money column is
# leftmost. 'profit'/'margin' match nothing here, so they're never the amount.
_AMOUNT_TIERS = (
    ("amount", "total", "net", "grand total", "subtotal", "value", "paid", "sum", "price"),
    _INCOME_WORDS,
    _EXPENSE_WORDS,
    ("zmw", "zk", "kwacha", "usd", "ngn", "kes", "zar"),
)


def excel_suggest_mapping(columns: list[str]) -> dict:
    """Best-guess mapping of spreadsheet columns to event fields."""
    suggestion: dict = {}
    used: set[str] = set()

    # Amount first, by specificity tier (see _AMOUNT_TIERS).
    for tier in _AMOUNT_TIERS:
        hit = next((c for c in columns if c not in used and any(h in _norm(c) for h in tier)), None)
        if hit:
            suggestion["amount"] = hit
            used.add(hit)
            break

    # Remaining fields by simple substring match, in column order.
    for field, hints in _COL_HINTS.items():
        for col in columns:
            if col in used:
                continue
            if any(h in _norm(col) for h in hints):
                suggestion[field] = col
                used.add(col)
                break
    return suggestion


def suggest_default_type(mapping: dict, default: str = "Expense") -> str:
    """Infer the default EventType from the chosen amount column's header, so
    'Revenue' defaults to Sale and 'Expenses' to Expense instead of always Expense."""
    cl = _norm(mapping.get("amount", ""))
    if any(w in cl for w in _INCOME_WORDS):
        return "Sale"
    if any(w in cl for w in _EXPENSE_WORDS):
        return "Expense"
    return default if default in EVENT_TYPES else "Expense"


def looks_like_summary(columns: list[str]) -> bool:
    """True when the sheet has BOTH income-like and expense-like money columns
    (e.g. a monthly P&L: Revenue | Expenses | Profit). That's a summary, not a
    transaction log — one import maps ONE amount column — so the UI can warn
    instead of silently booking revenue as an expense."""
    norm = [_norm(c) for c in columns]
    has_income  = any(any(w in c for w in _INCOME_WORDS)  for c in norm)
    has_expense = any(any(w in c for w in _EXPENSE_WORDS) for c in norm)
    return has_income and has_expense


def infer_type(value: str, default: str) -> str:
    cl = _norm(value)
    for keys, t in _TYPE_SYNONYMS:
        if any(k in cl for k in keys):
            return t
    return default if default in EVENT_TYPES else "Expense"


_ISO_DATE = re.compile(r"^\s*\d{4}[-/.]\d{1,2}[-/.]\d{1,2}")
# A time of day and nothing else. pandas reads "13:30" as today at 13:30.
_ONLY_A_TIME = re.compile(r"^\s*\d{1,2}[:h.]\d{2}(?::\d{2})?\s*(?:[ap]\.?m\.?|hrs?)?\s*$", re.I)

# Excel stores a date as the number of days since 30 Dec 1899. A cell that was
# never formatted as a date arrives as that bare number.
_EXCEL_EPOCH = datetime(1899, 12, 30, tzinfo=timezone.utc)
_LUSAKA = timezone(timedelta(hours=2))      # all year


def _stamp(dt: datetime) -> str:
    """A date from a file as it is stored, in UTC. A day with no time is that
    day. A day WITH a time is the clock on the owner's wall (a till's export
    says 23:40, and means 23:40 in Lusaka), not a time in London: read as UTC
    it stood two hours late, in the next day and, at a month's end, the next
    month."""
    if dt.tzinfo is None:
        midnight = (dt.hour, dt.minute, dt.second, dt.microsecond) == (0, 0, 0, 0)
        dt = dt.replace(tzinfo=timezone.utc if midnight else _LUSAKA)
    return dt.astimezone(timezone.utc).isoformat()


def _parse_date(value) -> str | None:
    """A date from a spreadsheet cell, a QR code or a receipt, as ISO UTC.

    Day-first is right for what a Zambian owner TYPES ("04/03/2026" is 4 March),
    and it was applied to everything. pandas honours dayfirst even on ISO
    strings, so "2026-03-04" came back as 3 April. Every real date cell in an
    Excel import arrives in exactly that form, and so does every date the
    receipt reader returns, so any day of the month up to the 12th was booked in
    the wrong month. Year-first text is never day-first.
    """
    if value is None or value == "":
        return None
    try:
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            # A plausible Excel serial (1955..2119); anything else is not a date.
            if not 20000 <= float(value) <= 80000:
                return None
            return _stamp((_EXCEL_EPOCH + timedelta(days=float(value))).replace(tzinfo=None))
        else:
            text = str(value).strip()
            if re.fullmatch(r"\d{5}(\.\d+)?", text):
                return _parse_date(float(text))
            if _ONLY_A_TIME.match(text) and not re.fullmatch(r"\d{1,2}\.\d{2}", text):
                return None
            # "15 Dec", "15/12", "Tue 15 Dec": the latest one that has happened.
            dm = sheetscan.day_month(text)
            if dm:
                when = sheetscan.date_without_year(*dm)
                return f"{when.isoformat()}T00:00:00+00:00" if when else None
            ts = pd.to_datetime(text, errors="coerce",
                                dayfirst=not _ISO_DATE.match(text))
            if pd.isna(ts):
                return None
            dt = ts.to_pydatetime()
        return _stamp(dt)
    except Exception:  # noqa: BLE001
        return None


# Which counterparty key a type expects, so a generic "name" column lands right.
_COUNTERPARTY_KEY = {
    "Sale": "customer", "CustomerPayment": "customer", "Refund": "customer",
    "Purchase": "supplier", "SupplierPayment": "supplier", "InventoryReceipt": "supplier",
    "Salary": "employee",
}


# A line whose date could not be read waits for the owner (nervous_system only
# confirms from 0.99 up). It used to be booked under today without a word.
UNDATED_CONFIDENCE = 0.5


def undated_note(raw, note=None) -> str:
    """The entry's note, opening with why its date needs looking at."""
    text = str(raw).strip()[:40] if raw not in (None, "") else ""
    why = (f'Date not read ("{text}"), so this is under the day it was imported. Check the date.' if text
           else "No date on this line, so it is under the day it was imported. Check the date.")
    return f"{why} {note or ''}".strip()[:300]


def rows_to_events(rows: list[dict], mapping: dict, defaults: dict | None = None) -> tuple[list, list]:
    """
    Map parsed spreadsheet rows → EventIn list (+ per-row errors for partial import).
    `mapping`: { date?, amount?, type?, description?, counterparty?, category? } → column names.
    `defaults`: { event_type, currency }. Rows are committed as user-reviewed
    (confidence 1.0) because they pass through the import preview before this call.
    """
    defaults = defaults or {}
    default_type = defaults.get("event_type", "Expense")
    currency = defaults.get("currency", "ZMW")
    events, errors = [], []

    def cell(row, field):
        col = mapping.get(field)
        return row.get(col) if col else None

    for i, row in enumerate(rows):
        try:
            etype = infer_type(str(cell(row, "type")), default_type) if mapping.get("type") else default_type
            # Where the figure came from: its row in what was imported (1 is
            # the first data row). The commit route adds the file and sheet.
            payload: dict = {"currency": currency, "import_row": i + 1}

            amt_raw = cell(row, "amount")
            amt, negative = _amount_and_sign(amt_raw)
            if amt is not None:
                if amt == 0:
                    # Not money: a K0 line is a blank or a heading, never a sale.
                    raise nervous.PipelineError("the amount is zero, so there is nothing to record.")
                payload["amount"] = amt
            reversal = False
            if negative and amt:
                if etype not in _REVERSAL_DIRECTION:
                    raise nervous.PipelineError(
                        f"the amount is negative ({amt_raw}). Fix it in the sheet, or import it as a refund.")
                payload["direction"] = _REVERSAL_DIRECTION[etype]
                payload["note_reversal"] = True
                payload["reversal_of"] = etype
                etype, reversal = "Refund", True

            desc = cell(row, "description")
            if desc not in (None, ""):
                payload["note"] = str(desc)[:300]

            cp = cell(row, "counterparty")
            if cp not in (None, ""):
                payload[_COUNTERPARTY_KEY.get(etype, "counterparty")] = str(cp)[:120]

            cat = cell(row, "category")
            if cat not in (None, ""):
                payload["category"] = str(cat)[:80]
            elif etype == "Expense" and "category" not in payload:
                payload["category"] = "general"  # Expense requires a category

            occurred = _parse_date(cell(row, "date"))
            undated = bool(mapping.get("date")) and occurred is None
            if undated:
                payload["note"] = undated_note(cell(row, "date"), payload.get("note"))

            ev = EventIn(
                event_type=etype,
                payload=payload,
                source="excel",
                occurred_at=occurred,
                # Reviewed in the import preview, except a negative line turned
                # into a refund here: that was AI-BOS's reading, so it waits for
                # the owner to confirm it (SAFEGUARD 0.4).
                # So does a line whose date could not be read: it is under
                # today's date only until they put the right one.
                confidence=UNDATED_CONFIDENCE if undated else 0.7 if reversal else 1.0,
            )
            nervous.validate(ev)          # fail fast so the row reports a clear error
            events.append(ev)
        except nervous.PipelineError as e:
            errors.append({"row": i, "error": str(e)})
        except Exception as e:  # noqa: BLE001
            errors.append({"row": i, "error": f"{type(e).__name__}: {e}"})

    return events, errors


# ══════════════════════════════════════════════════════════════════════════════
# Content-aware mapping — read the column, not just its name
# ══════════════════════════════════════════════════════════════════════════════
# excel_suggest_mapping() above reads headers. That is not enough on a real
# workbook: a column headed "2026-07-31" holds the date, "Details" holds the
# name, and "Column2" holds nothing at all. Every one of those is invisible to a
# header match, so a sheet whose headers are dates or blanks mapped to nothing
# and imported as nothing. Here the values themselves decide, and the header is
# only the tie-breaker.

_INDEXY = ("no", "no.", "s/n", "sn", "#", "item no", "line", "row", "id", "index", "count")


def _profile(rows: list, column: str) -> dict:
    """What kind of thing actually sits in this column."""
    vals = [r.get(column) for r in (rows or [])[:400]]
    vals = [v for v in vals if v is not None and str(v).strip() != ""]
    if not vals:
        return {"n": 0, "date": 0.0, "num": 0.0, "text": 0.0, "distinct": 0, "sequential": False}
    said = sheetscan._says_date(column)
    dated = [v for v in vals if sheetscan.reads_as_date(v, numeric=said)]
    dates = len(dated)
    nums = sum(1 for v in vals if sheetscan.is_number(v))
    texts = len(vals) - nums - sum(1 for v in dated if not sheetscan.is_number(v))
    numbers = [sheetscan.to_number(v) for v in vals if sheetscan.is_number(v)]
    numbers = [n for n in numbers if n is not None]
    # 1, 2, 3, 4 … is a line number, never a money figure.
    sequential = (len(numbers) >= 4
                  and all(float(n).is_integer() for n in numbers[:20])
                  and sorted(numbers)[:20] == list(range(int(min(numbers)),
                                                        int(min(numbers)) + len(numbers[:20]))))
    return {
        "n": len(vals),
        "date": dates / len(vals),
        "num": nums / len(vals),
        "text": max(texts, 0) / len(vals),
        "distinct": len({str(v) for v in vals}),
        "sequential": sequential,
        "spread": (max(numbers) - min(numbers)) if numbers else 0.0,
    }


def suggest_mapping(columns: list, rows: list | None = None) -> dict:
    """Best-guess column→field mapping, using the header AND what is in the column.

    Headers win where they are meaningful; where they are not (a date as a
    header, "Column2", a blank), the values decide. One column is never given
    two jobs."""
    columns = [str(c) for c in columns if not str(c).startswith("_")]
    mapping = {k: v for k, v in excel_suggest_mapping(columns).items() if v in columns}
    if not rows:
        return mapping
    prof = {c: _profile(rows, c) for c in columns}

    # A header match that the column itself contradicts is wrong. "Paid To" won
    # the amount column because the word "paid" is an amount hint, so every
    # amount in the import was a person's name and not one row could be booked.
    # The values get the final say on the two fields where being wrong is fatal.
    if mapping.get("amount") and prof[mapping["amount"]]["num"] < 0.5:
        mapping.pop("amount")
    if mapping.get("date") and prof[mapping["date"]]["date"] < 0.5:
        mapping.pop("date")
    used = set(mapping.values())

    def take(field: str, col: str) -> None:
        mapping[field] = col
        used.add(col)

    # A column literally called Date/Amount is what an unpivoted matrix produces.
    for field, exact in (("date", "date"), ("amount", "amount")):
        if field not in mapping:
            hit = next((c for c in columns if c.lower() == exact and c not in used), None)
            if hit:
                take(field, hit)

    if "date" not in mapping:
        best = max((c for c in columns if c not in used and prof[c]["n"]),
                   key=lambda c: (prof[c]["date"], -columns.index(c)), default=None)
        if best and prof[best]["date"] >= 0.6:
            take("date", best)

    if "amount" not in mapping:
        cands = [c for c in columns if c not in used
                 and prof[c]["num"] >= 0.7 and not prof[c]["sequential"]
                 and not any(h in _norm(c) for h in _INDEXY)
                 and prof[c]["date"] < 0.3]
        # The widest-ranging money column, not simply the leftmost number.
        best = max(cands, key=lambda c: (prof[c]["spread"], prof[c]["n"]), default=None)
        if best:
            take("amount", best)

    for field in ("counterparty", "description"):
        if field in mapping:
            continue
        cands = [c for c in columns if c not in used
                 and prof[c]["text"] >= 0.6 and prof[c]["distinct"] > 1]
        best = max(cands, key=lambda c: (prof[c]["distinct"], -columns.index(c)), default=None)
        if best:
            take(field, best)

    if "quantity" not in mapping:
        hit = next((c for c in columns if c not in used
                    and any(h in _norm(c) for h in ("qty", "quantity", "units", "pieces", "pcs"))), None)
        if hit:
            take("quantity", hit)

    return mapping
