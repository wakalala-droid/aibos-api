"""
AI-BOS Backend — FastAPI
Fixes: column detection, multi-sheet Excel, AI chat, cabinet, data studio
"""

import os
import re
import io
import json
import hashlib
import time
import uuid
import logging
import traceback
from pathlib import Path
from typing import Optional, List, Dict, Any

import numpy as np
import pandas as pd
from fastapi import FastAPI, File, Form, UploadFile, HTTPException, Query, Depends, Body, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

# ─── Engine imports ──────────────────────────────────────────────────────────
from engine import run_engine1
from engine2 import run_engine2, is_engine2_data
from engine3 import run_engine3
from intelligence import run_cross_engine
from extensions import generate_proposals  # SAFEGUARD Layer 2 (isolated from core)
import payments
import payment_accounts
import field_crypto
import paddle
import billing as billing_api

# ─── Evolution spine (additive — Directive Initiatives 5, 11, 12) ──────────────
# Isolated modules; the existing file-analysis endpoints above are untouched.
from db import get_db, supabase_enabled, db_health, schema_health, missing_schema
from auth import require_user
import entitlements
import ai_questions
import nervous_system as nervous
import digital_twin as twin
import ingestion
import sheetscan
import attach
import doc_ai
import business_memory as memory
import engine_interface as engines_api
import simulation
import products as products_api
import parties as parties_api
import customer_intel
import invoices as invoices_api
import cfo_tools
import actions as actions_api
import workers as workers_api
import chat_history
import apns
import webpush
import cabinet_store
import whatsapp_bot
import investigate as investigate_api
import books_check
import books_views
import debtors as debtors_api
import cash_forecast as cash_forecast_api
import bank_pack
import cash_plan
import cash_watch
import outlook as outlook_api
import track_record
import rec_store
import llm
import compliance as compliance_api
import loyverse
import membership
import businesses as businesses_api
import budgets as budgets_api
import interview as interview_api
import find_clients
import find_clients_routes
import seasons as seasons_api
import starter_book
import rate_limit
import exports as exports_api
import full_export
import pdfdoc
import schedule_items as schedule_api
import schedule_reminders
import payroll as payroll_api
import hospitality as hospitality_api
import guest_mail
import notify
import ocr
import identity as identity_api

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("aibos")

# `log` is the name eight call sites in this file already use, and it was never
# defined. Every one of them was a NameError waiting for its branch to run, and
# the worst sits on the money path: _grant_tier writes the tier, then calls
# log.info, which raises, and the except clause calls log.error, which raises
# again and propagates out of a function documented as best-effort. The customer
# had paid, the upgrade HAD been written, and the caller saw a failure.
#
# One alias fixes all of them and keeps both spellings working.
log = logger

def _finite_only(value):
    """Every NaN or infinity in a response body becomes null."""
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else None
    if isinstance(value, dict):
        return {k: _finite_only(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_only(v) for v in value]
    return value


class SafeJSONResponse(JSONResponse):
    """JSON that survives a NaN.

    The analysis engines run pandas over customers' own spreadsheets, and a
    blank or a division by zero there comes out as NaN. Standard JSON has no
    NaN, so the whole response failed to encode and the customer got a server
    error in place of every other figure that was fine. Only a body that
    actually holds one pays for the clean-up pass."""

    def render(self, content) -> bytes:
        try:
            return super().render(content)
        except ValueError:
            return super().render(_finite_only(content))


app = FastAPI(title="AI-BOS API", version="3.0.0", default_response_class=SafeJSONResponse)

# ─── CORS ────────────────────────────────────────────────────────────────────
# Browsers never call this API directly — the Next.js app talks to it
# server-to-server through /api/proxy, which is not subject to CORS. So the only
# legitimate cross-origin browser callers are our own web origins. Lock the
# allowlist to those (env-driven) instead of "*". Wildcard + credentials was both
# invalid per the CORS spec and an open invitation for any site to script us.
_origins = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
if not _origins:
    # Safe defaults: local dev only. Set ALLOWED_ORIGINS in prod (Railway) to the
    # real web origin(s), comma-separated, e.g. "https://ai-bos.website".
    _origins = ["http://localhost:3000", "http://127.0.0.1:3000"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=False,          # auth is a Bearer token, never a cookie
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    # X-Business-Id / X-Acting-As: which books a request is about. The chat
    # streams straight from the browser to here (the website's own relay cuts
    # any request off at 60 seconds), and without these two on the list the
    # browser refused to send the request at all.
    allow_headers=["Authorization", "Content-Type", "X-Business-Id", "X-Acting-As"],
)


# ─── CORS for the public booking surface ─────────────────────────────────────
# /public/stay/* is deliberately open to any origin. It carries no credentials,
# it is scoped to a token the owner chose to hand out, and the whole point of it
# is to be called from a property's own website — which lives on a different
# domain that nobody would remember to add to an allowlist.
#
# Making it depend on ALLOWED_ORIGINS would mean the site goes live, looks
# perfect, and every date check silently fails in the browser with a CORS error
# the owner will never see. That is the same shape of failure as the wrong
# Supabase key: a configuration step nobody knows they missed.
#
# /pay/stay/* joins it for the same reason: the website's checkout takes the
# payment itself (mobile money prompt or Lenco's card window) with the pay token
# the booking request handed back. Token-scoped, no credentials, throttled.
_PUBLIC_PREFIXES = ("/public/", "/pay/stay/")


@app.middleware("http")
async def _public_cors(request: Request, call_next):
    is_public = request.url.path.startswith(_PUBLIC_PREFIXES)
    if is_public and request.method == "OPTIONS":
        response = Response(status_code=204)
    else:
        response = await call_next(request)
    if is_public:
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Max-Age"] = "600"
    return response

# ─── In-memory cabinet (file storage across sessions) ────────────────────────
# Keyed by cabinet_id → {user_id, name, file_type, sheets, active_sheet, df_json,
# analysis}. Every entry is stamped with the owning user_id (from the verified
# JWT) so one tenant can never read/delete another's files (see _owned_cabinet).
CABINET: Dict[str, Dict[str, Any]] = {}

# Hard limits — this store is process-global in-memory, so without a cap a few
# large uploads would exhaust Railway's memory and evict every real user (DoS).
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(15 * 1024 * 1024)))  # 15 MB
MAX_CABINET_ENTRIES = int(os.environ.get("MAX_CABINET_ENTRIES", "500"))


def _enforce_upload_size(content: bytes) -> None:
    """Reject oversized uploads before any parsing work is done."""
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File too large. Maximum upload size is {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
        )


def _cabinet_put(cab_id: str, entry: Dict[str, Any], user_id: str) -> None:
    """Store an entry stamped with its owner, evicting the oldest if over cap.
    Write-through to Supabase Storage (audit #10) so uploads survive deploys —
    the dict stays as the hot cache, cabinet_store is the durability."""
    entry["user_id"] = user_id
    CABINET[cab_id] = entry
    while len(CABINET) > MAX_CABINET_ENTRIES:
        oldest = next(iter(CABINET))
        CABINET.pop(oldest, None)
    cabinet_store.persist(get_db(), cab_id, entry)   # best-effort, never raises


def _owned_cabinet(cabinet_id: str, user_id: str) -> Dict[str, Any]:
    """Return the caller's cabinet entry or raise 404. Never leak another
    tenant's data — a wrong/foreign id is indistinguishable from 'not found'.
    On a memory miss (fresh process after a deploy) falls through to Storage."""
    entry = CABINET.get(cabinet_id)
    if not entry or entry.get("user_id") != user_id:
        entry = cabinet_store.load(get_db(), cabinet_id, user_id)
        if entry:
            CABINET[cabinet_id] = entry              # warm the cache, no re-persist
    if not entry or entry.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Not found in cabinet")
    return entry


# ─── The latest analysis per business (5 Oct 2026) ───────────────────────────
# The till reports (Engine 3) and the customer reports (Engine 2) read from the
# last file of that kind. That analysis lived only in the browser tab that
# uploaded it, so after a reload, or on another device, the till reports showed
# "Needs your till data" although the owner had uploaded their till file that
# morning. Each business now keeps its latest analysis per engine in
# business_memory (kind "latest_analysis", key "<engine>:<business>"), and
# GET /analysis/latest hands it back on every visit.
_LATEST_KIND = "latest_analysis"


def _latest_key(engine: str, business_id: Optional[str]) -> str:
    return f"{engine}:{business_id or 'default'}"


def _plain_json(obj: Any) -> Any:
    """numpy numbers and dates in an analysis, made plain for a JSON column."""
    return json.loads(json.dumps(obj, default=lambda o: o.item() if hasattr(o, "item") else str(o)))


def _remember_latest(user_id: str, x_business_id: Optional[str], x_acting_as: Optional[str],
                     engine: str, cab_id: str, filename: str, payload: Dict[str, Any]) -> None:
    """Keep this analysis as the business's latest for its engine. Best-effort:
    a failure here never fails the upload the owner is waiting on."""
    try:
        db = get_db()
        if db is None:
            return
        ctx = membership.resolve_context(user_id, db=db, acting_as=x_acting_as)
        biz = businesses_api.resolve_business_id(db, ctx.tenant, x_business_id)
        from datetime import datetime, timezone
        memory.remember(db, ctx.tenant, _LATEST_KIND, _latest_key(engine, biz), {
            "at": datetime.now(timezone.utc).isoformat(),
            "cabinet_id": cab_id, "filename": filename,
            "payload": _plain_json({k: v for k, v in payload.items() if k != "content"}),
        })
    except Exception as exc:  # noqa: BLE001
        logger.info("latest %s analysis not remembered: %s", engine, exc)


# ══════════════════════════════════════════════════════════════════════════════
# COLUMN DETECTION — 4-PASS FAULT-TOLERANT
# ══════════════════════════════════════════════════════════════════════════════

def _resolve_columns(df: pd.DataFrame):
    """
    Returns (revenue_col, cost_col, month_col) using ACTUAL DataFrame column names.
    Never returns alias strings — always returns the real column as it exists in df.
    """
    cols_lower = {c.lower().strip(): c for c in df.columns}

    rev_col = cost_col = month_col = profit_col = None

    # ── PASS 1: Exact alias match ─────────────────────────────────────────────
    # Ordered by priority (most-specific / most-complete first). These MUST be
    # ordered sequences, not sets — set iteration order is non-deterministic, so
    # a workbook with several cost-like columns (e.g. both "COGS" and "Total
    # Expenses") would otherwise resolve to a different column on each upload.
    REVENUE_EXACT = (
        "total revenue", "net revenue", "gross revenue",
        "total sales", "net sales", "gross sales",
        "total income", "gross income",
        "sales revenue (zmw)", "sales revenue zmw", "sales revenue",
        "revenue (zmw)", "revenue_(zmw)", "revenue zmw", "sales zmw",
        "income zmw", "revenue", "sales", "income",
        "turnover", "takings", "receipts",
    )
    COST_EXACT = (
        "total costs", "total expenses", "total expenses (zmw)",
        "operating expenses", "operating costs", "cost of sales",
        "expenses (zmw)", "expenses zmw", "costs (zmw)", "cost (zmw)",
        "cogs (zmw)", "cogs", "costs", "expenses", "expenditure",
        "outgoings", "cost", "expense",
    )
    PROFIT_EXACT = (
        "net profit", "operating profit", "gross profit",
        "profit (zmw)", "profit zmw", "net income", "profit",
    )

    for alias in REVENUE_EXACT:
        if alias in cols_lower:
            rev_col = cols_lower[alias]
            break

    for alias in COST_EXACT:
        if alias in cols_lower:
            cost_col = cols_lower[alias]
            break

    for alias in PROFIT_EXACT:
        if alias in cols_lower:
            profit_col = cols_lower[alias]
            break

    # ── PASS 2: Partial substring match ──────────────────────────────────────
    REVENUE_PARTIALS = ("revenue", "sales", "income", "turnover", "takings")
    COST_PARTIALS    = ("cost", "expense", "expenditure", "cogs", "outgoing", "overhead")

    if rev_col is None:
        for cl, orig in cols_lower.items():
            if orig == cost_col:
                continue
            if any(p in cl for p in REVENUE_PARTIALS):
                rev_col = orig
                break

    if cost_col is None:
        for cl, orig in cols_lower.items():
            if orig == rev_col:
                continue
            if any(p in cl for p in COST_PARTIALS):
                cost_col = orig
                break

    if profit_col is None:
        for cl, orig in cols_lower.items():
            if orig in (rev_col, cost_col):
                continue
            if "profit" in cl or "margin" in cl:
                profit_col = orig
                break

    # ── PASS 3: Cost synthesis — Costs = Revenue − Profit ────────────────────
    if rev_col is not None and cost_col is None and profit_col is not None:
        rev_series = pd.to_numeric(df[rev_col], errors="coerce").fillna(0)
        pft_series = pd.to_numeric(df[profit_col], errors="coerce").fillna(0)
        df["_costs_synth"] = rev_series - pft_series
        cost_col = "_costs_synth"
        logger.info("Cost synthesis: %s - %s → _costs_synth", rev_col, profit_col)

    # ── PASS 4: Numeric fallback ──────────────────────────────────────────────
    if rev_col is None or cost_col is None:
        numeric_cols = [
            c for c in df.columns
            if pd.api.types.is_numeric_dtype(df[c])
            and c not in (rev_col, cost_col, "_costs_synth")
        ]
        sums = {c: pd.to_numeric(df[c], errors="coerce").sum() for c in numeric_cols}
        sorted_cols = sorted(sums, key=lambda c: sums[c], reverse=True)
        if rev_col is None and len(sorted_cols) >= 1:
            rev_col = sorted_cols[0]
            logger.warning("Numeric fallback for revenue: %s", rev_col)
        if cost_col is None and len(sorted_cols) >= 2:
            cost_col = sorted_cols[1]
            logger.warning("Numeric fallback for cost: %s", cost_col)

    # ── Month column ──────────────────────────────────────────────────────────
    TIME_KEYWORDS = {
        "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep",
        "oct", "nov", "dec", "january", "february", "march", "april",
        "june", "july", "august", "september", "october", "november",
        "december", "q1", "q2", "q3", "q4",
    }
    # A genuine time column is text/dates, never a money/quantity series. Skip
    # numeric columns whose name merely *contains* a time word (e.g. "Monthly
    # Savings (ZMW)") so they aren't mistaken for the period axis.
    MONEY_TOKENS = (
        "zmw", "revenue", "cost", "saving", "profit", "price", "value",
        "sales", "income", "cogs", "margin", "units", "demand", "qty",
    )
    for cl, orig in cols_lower.items():
        if any(kw in cl for kw in ("month", "date", "period", "quarter", "week", "year")):
            if pd.api.types.is_numeric_dtype(df[orig]) and any(t in cl for t in MONEY_TOKENS):
                continue
            month_col = orig
            break
    if month_col is None:
        for cl, orig in cols_lower.items():
            try:
                sample = df[orig].dropna().head(5).astype(str).str.lower()
                if sample.apply(lambda v: any(kw in v for kw in TIME_KEYWORDS)).any():
                    month_col = orig
                    break
            except Exception:
                pass

    logger.info(
        "Column resolution → rev=%s | cost=%s | month=%s | profit=%s",
        rev_col, cost_col, month_col, profit_col,
    )
    return rev_col, cost_col, month_col


# ══════════════════════════════════════════════════════════════════════════════
# SHEET SELECTOR — FIND BEST SHEET FOR FINANCIAL DATA
# ══════════════════════════════════════════════════════════════════════════════

def _find_best_sheet(xl_file: pd.ExcelFile) -> str:
    """Return the sheet name most likely to contain financial data."""
    best_sheet = xl_file.sheet_names[0]
    best_score = -1
    for sheet in xl_file.sheet_names:
        try:
            df = xl_file.parse(sheet, header=None, nrows=50)
            score = 0
            all_text = " ".join(
                str(v).lower() for v in df.values.flatten() if pd.notna(v)
            )
            for kw in ("revenue", "sales", "income", "profit", "cost",
                       "expense", "zmw", "kwacha", "total", "month"):
                if kw in all_text:
                    score += 1
            num_cols = sum(
                1 for c in df.columns
                if pd.to_numeric(df[c], errors="coerce").notna().sum() > len(df) * 0.3
            )
            score += num_cols
            if score > best_score:
                best_score = score
                best_sheet = sheet
        except Exception:
            pass
    logger.info("Best sheet selected: %s (score=%d)", best_sheet, best_score)
    return best_sheet


def _detect_header_row(xl, sheet: str) -> int:
    """Which row of this sheet names the columns (0-based), for pandas `header=`.

    pandas assumes row 1. Real books almost never are: a title sits on row 1, the
    headers on row 3 or 4, sometimes with a blank row between them and the data.
    Assuming row 1 is how a fifteen-sheet workbook came back as twenty-six
    columns called "Unnamed: 0" … "Unnamed: 25", with no amount and no date, so
    there was nothing to map and nothing to import."""
    try:
        head = xl.parse(sheet, header=None, nrows=80)
        grid = [[None if (v != v) else v for v in row] for row in head.values.tolist()]
        grid = sheetscan._trim(grid)
        if not grid:
            return 0
        blocks = sheetscan._blocks(grid)
        if not blocks:
            return 0
        a, b = blocks[0]
        return sheetscan._pick_header(grid, a, b)
    except Exception as exc:  # noqa: BLE001 — never fail an upload over this
        logger.info("header detection fell back to row 1 on %s: %s", sheet, exc)
        return 0


def _load_sheet(content: bytes, filename: str, sheet_name: Optional[str] = None) -> tuple:
    """
    Load a specific sheet from an Excel file.
    Returns (df, all_sheet_names, selected_sheet_name).
    """
    ext = filename.rsplit(".", 1)[-1].lower()
    engine = "xlrd" if ext == "xls" else "openpyxl"

    xl = pd.ExcelFile(io.BytesIO(content), engine=engine)
    all_sheets = xl.sheet_names

    if sheet_name and sheet_name in all_sheets:
        selected = sheet_name
    else:
        selected = _find_best_sheet(xl)

    df = xl.parse(selected, header=_detect_header_row(xl, selected))

    # Drop rows/cols that are entirely NaN
    df.dropna(how="all", inplace=True)
    df.dropna(axis=1, how="all", inplace=True)
    df.reset_index(drop=True, inplace=True)

    return df, all_sheets, selected


# ══════════════════════════════════════════════════════════════════════════════
# FILE TYPE DETECTION
# ══════════════════════════════════════════════════════════════════════════════

def _ledger_rollup(content: bytes, filename: str, only_sheet: str | None = None) -> dict:
    """Every sheet of a file of transactions, added up together.

    Returns months, and the breakdowns that make them mean something: how the
    money moved, what it went on, and which sheet each figure came from. The
    engines only need the months; the rest is what the owner actually asks
    about once they can see it.

    `only_sheet` narrows it to one sheet, for looking at a single tab. Nothing
    else changes, so a sheet cannot be unreadable on its own but fine together."""
    try:
        scanned = sheetscan.scan(content, filename)
    except Exception as exc:  # noqa: BLE001
        logger.info("ledger rollup: could not read %s (%s)", filename, exc)
        return {"monthly": [], "counted": 0, "sheets": [], "methods": {},
                "categories": {}, "per_sheet": {}, "skipped_sheets": []}

    months: dict = {}
    methods: dict = {}
    categories: dict = {}
    per_sheet: dict = {}
    sheets_used: list = []
    counted = 0

    for table in scanned.get("tables", []):
        if only_sheet and table["sheet"] != only_sheet:
            continue
        mapping = ingestion.suggest_mapping(table["columns"], table["rows"])
        amt_col, date_col = mapping.get("amount"), mapping.get("date")
        if not amt_col or not date_col:
            continue
        name_cols = _text_columns(table, mapping)
        method_col = _method_column(table)
        heading = _heading(table, mapping)
        hint = attach.classify_text(heading) if heading else None

        for row in table["rows"]:
            if row.get("_is_total"):
                continue
            amount = sheetscan.to_number(row.get(amt_col))
            when = ingestion._parse_date(row.get(date_col))
            if not amount or not when:
                continue
            text = " ".join(str(row.get(c) or "") for c in name_cols).strip()
            direction = row.get("Direction")

            if direction == "in":
                kind = attach.classify_direction(text)["kind"]
                if kind in ("banking", "funding"):
                    continue                       # moved or put in, not earned
                if row.get("_reversal"):            # a cost reversed, not income
                    key = when[:7]
                    months.setdefault(key, {"month": key, "revenue": 0.0, "costs": 0.0})
                    months[key]["costs"] -= abs(amount)
                    counted += 1
                    continue
                bucket = "revenue"
            elif direction == "out":
                if attach.is_banking(text):
                    continue                       # moved, not spent
                bucket = "costs"
            else:
                bucket = "revenue" if attach.classify_direction(text)["kind"] == "sale" else "costs"

            key = when[:7]
            slot = months.setdefault(key, {"month": key, "revenue": 0.0, "costs": 0.0})
            slot[bucket] += abs(amount)
            counted += 1

            sheet = table["sheet"]
            if sheet not in sheets_used:
                sheets_used.append(sheet)
            ps = per_sheet.setdefault(sheet, {"sheet": sheet, "revenue": 0.0,
                                              "costs": 0.0, "rows": 0})
            ps[bucket] += abs(amount)
            ps["rows"] += 1

            # Where the money moved, and what it went on — only for costs, so a
            # "biggest spend" list is about spending.
            if bucket == "costs":
                method = attach.payment_method_of(row.get(method_col)) if method_col else ""
                if method:
                    methods[method] = round(methods.get(method, 0.0) + abs(amount), 2)
                verdict = attach.classify_text(text)
                cat = (verdict.get("detail")
                       or ("salaries" if verdict["kind"] == "wages" else None)
                       or ("stock" if verdict["kind"] == "stock" else None)
                       or "other")
                categories[cat] = round(categories.get(cat, 0.0) + abs(amount), 2)

    for v in months.values():
        v["revenue"] = round(v["revenue"], 2)
        v["costs"] = round(v["costs"], 2)
    for v in per_sheet.values():
        v["revenue"] = round(v["revenue"], 2)
        v["costs"] = round(v["costs"], 2)

    skipped = [s["name"] for s in scanned.get("sheets", [])
               if s["name"] not in sheets_used and not only_sheet]
    return {
        "monthly": [months[k] for k in sorted(months)],
        "counted": counted,
        "sheets": sheets_used,
        "skipped_sheets": skipped,
        "methods": methods,
        "categories": categories,
        "per_sheet": [per_sheet[k] for k in per_sheet],
    }


def _ledger_to_monthly(content: bytes, filename: str, only_sheet: str | None = None):
    """The months alone, as a DataFrame, or None when this is not a ledger.

    Three transactions is the bar for deciding a WHOLE FILE is a ledger, so a
    summary with a stray date column is not mistaken for one. A single sheet the
    owner has explicitly asked to see is different: one figure on it is still
    their money, and answering "nothing here" about a sheet they can see with
    their own eyes is worse than showing them a short month."""
    out = _ledger_rollup(content, filename, only_sheet)
    floor = 1 if only_sheet else 3
    if out["counted"] < floor or not out["monthly"]:
        return None
    logger.info("ledger rollup: %s rows over %s months across %s sheet(s) from %s",
                out["counted"], len(out["monthly"]), len(out["sheets"]), filename)
    return pd.DataFrame(out["monthly"])


def _far_off_months(months: list) -> list:
    """Months sitting years away from the rest — almost always a typed year.

    Never dropped: it is the owner's money and only they know which year they
    meant. Named, so they can see it and fix the sheet."""
    if len(months) < 3:
        return []
    ordinals = sorted(int(m[:4]) * 12 + int(m[5:7]) for m in months)
    middle = ordinals[len(ordinals) // 2]
    out = []
    for m in months:
        if abs((int(m[:4]) * 12 + int(m[5:7])) - middle) > 18:      # more than 18 months adrift
            out.append(m)
    return sorted(out)


def _detect_file_type(filename: str, df: pd.DataFrame) -> str:
    """Detect which engine should handle this file."""
    name_lower = filename.lower()

    # POS files — Engine 3
    pos_signals = ["pos", "category", "item_sales", "item sales", "menu", "debonairs",
                   "restaurant pos", "sales_by", "by_category"]
    if any(s in name_lower for s in pos_signals):
        return "engine3"

    # Check column signals
    all_cols = " ".join(df.columns.astype(str).str.lower())
    if "sku" in all_cols or "units sold" in all_cols or "category" in all_cols:
        if "month" not in all_cols:
            return "engine3"

    # Customer data — Engine 2
    customer_signals = ["customer", "client", "transaction", "order", "purchase", "rfm"]
    if any(s in name_lower for s in customer_signals):
        return "engine2"
    if any(s in all_cols for s in ("customer", "client_id", "transaction", "order_id")):
        return "engine2"

    # Default — Engine 1
    return "engine1"


# ══════════════════════════════════════════════════════════════════════════════
# MONTHLY ROWS — one builder for the first upload and every sheet switch
# ══════════════════════════════════════════════════════════════════════════════

_MONTH_ABBR = ("jan", "feb", "mar", "apr", "may", "jun",
               "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH_WORD = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?", re.I)
_YEAR4 = re.compile(r"\b(19|20)\d{2}\b")
_YEAR2_TAIL = re.compile(r"[-'\s/](\d{2})\s*$")
_ISO_PERIOD = re.compile(r"^\s*(\d{4})[-/.](\d{1,2})(?:[-/.]\d{1,2})?")
_DMY_PERIOD = re.compile(r"^\s*(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})")

# Summary lines appended under many exports. Matched as WHOLE words: the old
# substring test dropped any period merely containing "sum" or "mean", so a
# "Summer sale" row vanished from the P&L.
_SUMMARY_LABEL = re.compile(
    r"\b(total|totals|grand total|sum|subtotal|average|avg|mean|ytd|year to date)\b", re.I)


def _period_key(label) -> Optional[tuple]:
    """(year, month) for a period label, or None when it has no dated month.

    Years are required. "January 2024, January 2025" used to sort by month name
    alone, which interleaved two years into Jan, Jan, Feb, Feb and scrambled
    every trend, forecast and anomaly built on top. And a label with a month but
    no year says nothing about order across a year end (Nov, Dec, Jan of a
    financial year), so those keep the order the file gave them.
    """
    s = str(label or "").strip()
    if not s or s.lower() in ("nan", "none", "nat"):
        return None
    m = _ISO_PERIOD.match(s)
    if m and 1 <= int(m.group(2)) <= 12:
        return (int(m.group(1)), int(m.group(2)))
    m = _DMY_PERIOD.match(s)
    if m and 1 <= int(m.group(2)) <= 12:
        return (int(m.group(3)), int(m.group(2)))
    word = _MONTH_WORD.search(s)
    if not word:
        return None
    month = _MONTH_ABBR.index(word.group(1).lower()) + 1
    y4 = _YEAR4.search(s)
    if y4:
        return (int(y4.group(0)), month)
    y2 = _YEAR2_TAIL.search(s)
    if y2:
        return (2000 + int(y2.group(1)), month)
    return None


def _monthly_rows(df: pd.DataFrame, rev_col, cost_col, month_col) -> List[Dict[str, Any]]:
    """[{month, revenue, costs, profit, margin}] in the order time actually ran."""
    revenues = pd.to_numeric(df[rev_col], errors="coerce").fillna(0).tolist()
    costs = pd.to_numeric(df[cost_col], errors="coerce").fillna(0).tolist()
    months = (df[month_col].astype(str).tolist() if month_col
              else [f"Period {i+1}" for i in range(len(revenues))])

    rows = []
    for m, r, c in zip(months, revenues, costs):
        label = str(m).strip()
        key = _period_key(label)
        is_blank = label.lower() in ("", "nan", "none", "nat")
        # Summary/total rows at the bottom of an export are not a period and
        # would double-count. A row that names a real dated month is kept.
        if (is_blank or _SUMMARY_LABEL.search(label)) and key is None:
            continue
        profit = r - c
        rows.append({
            "month": m,
            "revenue": round(r, 2),
            "costs": round(c, 2),
            "profit": round(profit, 2),
            "margin": round((profit / r * 100) if r else 0, 2),
            "_key": key,
        })

    keys = [row["_key"] for row in rows]
    if rows and all(k is not None for k in keys) and keys != sorted(keys):
        rows.sort(key=lambda row: row["_key"])          # stable: equal periods keep file order
    for row in rows:
        row.pop("_key", None)
    return rows


def _engine1_file_analysis(df: pd.DataFrame, rev_col, cost_col, month_col) -> Dict[str, Any]:
    """Everything the first upload derives from a sheet: rows, Engine 1, the
    read-fidelity manifest, the per-item breakdown and the honesty gate. The
    sheet switch used to rebuild only the first two, so a switched sheet kept
    the PREVIOUS sheet's manifest, summary rows were counted as periods, and a
    sheet with no dates still got a fabricated forecast."""
    monthly_rows = _monthly_rows(df, rev_col, cost_col, month_col)
    e1_result = run_engine1(monthly_rows)
    manifest = _build_manifest(df, rev_col, cost_col, month_col)
    units_col = next((c["name"] for c in manifest["columns"] if c["role"] == "units"), None)
    breakdown = (
        _build_item_breakdown(df, manifest["grouping_column"], rev_col, cost_col, units_col)
        if manifest["data_shape"] == "cross_sectional" else []
    )
    # Honesty: with no time axis, a forecast / period-anomalies would be
    # fabricated over non-time rows. Suppress them and say why.
    if manifest["data_shape"] == "cross_sectional":
        e1_result["forecast"] = None
        e1_result["anomalies"] = []
        e1_result["forecast_note"] = (
            "Not available — this file has no time/period column, so a forecast "
            "would be fabricated. Add a Month/Date column to unlock trends."
        )
    return {"monthly": monthly_rows, "analysis": e1_result,
            "manifest": manifest, "breakdown": breakdown}


# ══════════════════════════════════════════════════════════════════════════════
# READ-FIDELITY LAYER  (SAFEGUARD.md — Layer 1)
# Classifies every column with a confidence, detects whether the file has a real
# time axis, flags missing/unknown columns, and (for item-level files) produces a
# per-item breakdown. Purely additive — it never changes how existing time-series
# files are analysed.
# ══════════════════════════════════════════════════════════════════════════════

def _classify_column(name: str, series: "pd.Series", rev_col, cost_col, month_col):
    """Return (role, confidence, reason) for a single column."""
    cl = str(name).lower().strip()
    is_numeric = pd.api.types.is_numeric_dtype(series) or \
        pd.to_numeric(series, errors="coerce").notna().mean() > 0.6

    # Exact role from the resolver (highest confidence — already validated).
    if name == rev_col:  return ("revenue", 0.95, "matched the revenue resolver")
    if name == cost_col: return ("cost",    0.95, "matched the cost resolver")
    if month_col and name == month_col:
        return ("period", 0.95, "matched the time/period resolver")

    # Keyword roles.
    kw = [
        (("profit margin", "margin (%)", "margin"), "margin", 0.8),
        (("profit",),                                "profit", 0.8),
        (("price per unit", "unit price", "price"),  "price", 0.75),
        (("cost per unit", "unit cost"),             "unit_cost", 0.8),
        # demand BEFORE units — "Base Demand (Units)" must read as demand, not as
        # the units-sold column (else per-unit/lift metrics grab the wrong column).
        (("base demand", "demand"),                  "demand", 0.7),
        (("promotion multiplier", "multiplier", "promo"), "multiplier", 0.7),
        (("units sold", "adjusted units", "quantity", "qty", "volume", "units"), "units", 0.75),
        (("revenue", "sales", "income", "turnover"), "revenue", 0.6),
        (("cost", "expense", "cogs", "expenditure", "overhead"), "cost", 0.6),
        (("date", "month", "period", "quarter", "week", "year"), "period", 0.6),
        (("customer", "client"),                     "customer", 0.6),
        (("category", "type", "item", "product", "sku", "name"), "item", 0.65),
    ]
    for needles, role, conf in kw:
        if any(nd in cl for nd in needles):
            return (role, conf, f"name contains '{next(nd for nd in needles if nd in cl)}'")

    # Dtype-only fallback — low confidence, surfaced as a candidate for a proposal.
    if not is_numeric:
        nun = series.nunique(dropna=True)
        if 1 < nun < max(2, len(series)):
            return ("item", 0.45, "text column with repeated values")
    return ("unknown", 0.3, "could not confidently map this column")


def _detect_grouping_column(df: "pd.DataFrame"):
    """A repeated categorical key (e.g. 'Flower Type') that lets us group per-item."""
    best, best_score = None, 0.0
    n = len(df)
    if n == 0:
        return None
    for c in df.columns:
        s = df[c]
        if pd.api.types.is_numeric_dtype(s):
            continue
        nun = s.nunique(dropna=True)
        if nun <= 1 or nun >= n:        # all-same or all-unique → not a grouping key
            continue
        score = 1.0 - (nun / n)          # fewer distinct groups → stronger key
        if any(k in str(c).lower() for k in ("type", "category", "item", "product", "sku", "name")):
            score += 0.3
        if score > best_score:
            best, best_score = c, score
    return best


def _build_manifest(df: "pd.DataFrame", rev_col, cost_col, month_col):
    """The read-fidelity manifest — see SAFEGUARD.md §1.(1)."""
    columns = []
    for c in df.columns:
        role, conf, reason = _classify_column(c, df[c], rev_col, cost_col, month_col)
        sample = next((str(v) for v in df[c].tolist() if v is not None and str(v) != "nan"), "")
        columns.append({"name": str(c), "role": role, "confidence": round(conf, 2),
                        "reason": reason, "sample": sample[:40]})

    data_shape = "time_series" if month_col else "cross_sectional"
    grouping = None if month_col else _detect_grouping_column(df)
    unknown = [c["name"] for c in columns if c["role"] == "unknown"]

    flags = []
    if data_shape == "cross_sectional":
        flags.append("No date/period column detected — trends and forecasts are NOT "
                     "shown (they would be fabricated). Add a Month/Date column to unlock them.")
        if grouping:
            flags.append(f"Rows are grouped by '{grouping}' — read as per-item economics, "
                         f"not as a time series.")
    if unknown:
        flags.append(f"{len(unknown)} column(s) not mapped to a known engine input "
                     f"({', '.join(unknown[:4])}) — candidates for a new function.")

    return {
        "data_shape": data_shape,
        "columns": columns,
        "flags": flags,
        "unknown_columns": unknown,
        "grouping_column": str(grouping) if grouping is not None else None,
    }


def _build_item_breakdown(df, grouping_col, rev_col, cost_col, units_col=None):
    """Per-item P&L (and units, when present) for item-level files. Feeds both the
    Operations view and the AI CFO context so it can answer item-level questions
    like 'which product sold most'."""
    if not grouping_col or grouping_col not in df.columns:
        return []
    rev = pd.to_numeric(df[rev_col], errors="coerce").fillna(0) if rev_col in df.columns else 0
    cost = pd.to_numeric(df[cost_col], errors="coerce").fillna(0) if cost_col in df.columns else 0
    has_units = bool(units_col and units_col in df.columns)
    units = pd.to_numeric(df[units_col], errors="coerce").fillna(0) if has_units else 0
    work = pd.DataFrame({
        "_grp": df[grouping_col].astype(str), "_rev": rev, "_cost": cost,
        "_units": units if has_units else 0,
    })
    rows = []
    for grp, g in work.groupby("_grp"):
        r = float(g["_rev"].sum())
        c = float(g["_cost"].sum())
        p = r - c
        row = {
            "item": grp,
            "revenue": round(r, 2),
            "costs": round(c, 2),
            "profit": round(p, 2),
            "margin": round((p / r * 100) if r else 0, 2),
            "rows": int(len(g)),
        }
        if has_units:
            row["units"] = round(float(g["_units"].sum()), 2)
        rows.append(row)
    # Rank by units when we have them (answers "sold most"), else by revenue.
    rows.sort(key=lambda x: x.get("units", x["revenue"]), reverse=True)
    return rows


# ══════════════════════════════════════════════════════════════════════════════
# RICH CONTEXT BUILDER FOR AI CFO
# ══════════════════════════════════════════════════════════════════════════════

def _build_ai_context(
    analysis: Dict[str, Any],
    monthly_rows: List[Dict[str, Any]],
    df: pd.DataFrame,
    filename: str,
    sheet_name: Optional[str] = None,
) -> str:
    """
    Build rich context string injected into the AI system prompt.
    monthly_rows: the normalised [{month, revenue, costs, profit, margin}] list
    analysis:     the raw engine output dict (forecast, anomalies, breakeven, etc.)
    df:           original DataFrame for column-level summary
    """
    lines = [
        "=== BUSINESS DATA CONTEXT ===",
        f"File: {filename}" + (f" | Sheet: {sheet_name}" if sheet_name else ""),
        "",
    ]

    # ── Raw column summary ────────────────────────────────────────────────────
    numeric_cols = df.select_dtypes(include=[np.number]).columns.tolist()
    if numeric_cols:
        lines.append("RAW COLUMN SUMMARY:")
        for col in numeric_cols[:8]:
            series = pd.to_numeric(df[col], errors="coerce").dropna()
            if len(series):
                lines.append(
                    f"  {col}: total={series.sum():,.0f} | avg={series.mean():,.0f}"
                    f" | min={series.min():,.0f} | max={series.max():,.0f}"
                )
        lines.append("")

    # ── Normalised monthly P&L ────────────────────────────────────────────────
    if monthly_rows:
        total_rev    = sum(m.get("revenue", 0) for m in monthly_rows)
        total_cost   = sum(m.get("costs",   0) for m in monthly_rows)
        total_profit = sum(m.get("profit",  0) for m in monthly_rows)
        avg_margin   = (total_profit / total_rev * 100) if total_rev else 0

        best  = max(monthly_rows, key=lambda m: m.get("revenue", 0))
        worst = min(monthly_rows, key=lambda m: m.get("revenue", 0))

        lines += [
            "FINANCIAL PERFORMANCE:",
            f"  Total Revenue:      K{total_rev:,.0f}",
            f"  Total Costs:        K{total_cost:,.0f}",
            f"  Total Profit:       K{total_profit:,.0f}",
            f"  Avg Profit Margin:  {avg_margin:.1f}%",
            f"  Best Period:        {best.get('month','?')} — K{best.get('revenue',0):,.0f}",
            f"  Worst Period:       {worst.get('month','?')} — K{worst.get('revenue',0):,.0f}",
            "",
            "MONTH-BY-MONTH BREAKDOWN:",
        ]
        for m in monthly_rows:
            name   = m.get("month", "?")
            rev    = m.get("revenue", 0)
            cost   = m.get("costs",   0)
            profit = m.get("profit",  0)
            margin = m.get("margin",  0)
            trend  = "▲" if profit > 0 else "▼"
            lines.append(
                f"  {name:<12} Rev K{rev:>10,.0f} | Cost K{cost:>10,.0f}"
                f" | Profit K{profit:>9,.0f} | Margin {margin:>5.1f}% {trend}"
            )
        lines.append("")

    # ── Engine analysis extras ────────────────────────────────────────────────
    if analysis:
        fc = analysis.get("forecast") or {}
        if fc:
            lines.append(f"FORECAST: Next period revenue ≈ K{fc.get('next_revenue', 0):,.0f}")

        anomalies = analysis.get("anomalies") or []
        if anomalies:
            lines.append(f"ANOMALIES DETECTED ({len(anomalies)}):")
            for a in anomalies[:5]:
                lines.append(f"  - {a.get('month','?')}: {a.get('description', str(a))}")

        be = analysis.get("breakeven") or {}
        if be:
            lines.append(f"BREAKEVEN REVENUE: K{be.get('breakeven_revenue', 0):,.0f}")

        cats = analysis.get("categories") or []
        if cats:
            lines.append("POS CATEGORIES:")
            for cat in cats[:8]:
                lines.append(
                    f"  {cat.get('name','?')}: {cat.get('units',0):,.0f} units | K{cat.get('value',0):,.0f}"
                )

    lines += [
        "",
        "=== YOUR ROLE ===",
        "You are the AI CFO for this business. Answer EVERY question using the specific numbers above.",
        "Always prefix currency with K (Kwacha). Never use $.",
        "Cite the actual months and figures in your answers.",
        "Give actionable CFO-level recommendations, not just observations.",
        "If the data doesn't cover what's asked, say so and suggest what data would be needed.",
    ]

    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════════════
# UPLOAD ENDPOINT
# ══════════════════════════════════════════════════════════════════════════════

@app.post("/upload")
def upload_file(
    file: UploadFile = File(...),
    sheet_name: Optional[str] = Query(None),
    cabinet_id: Optional[str] = Query(None),
    # Each upload runs pandas over up to 15 MB and can ask the AI model for a
    # summary: throttled so one account cannot tie up the server or the bill.
    user_id: str = Depends(rate_limit.limiter("upload", 20, 60)),
    # Which books this file belongs to, so its till or customer analysis is
    # kept as that business's latest (see _remember_latest).
    x_business_id: Optional[str] = Header(default=None),
    x_acting_as: Optional[str] = Header(default=None),
):
    """
    Upload a file and run engine analysis.
    Returns full analysis + sheet list + cabinet_id for re-use.
    """
    try:
        content = file.file.read()
        _enforce_upload_size(content)
        filename = file.filename or "upload"
        ext = filename.rsplit(".", 1)[-1].lower()

        # If re-using a cabinet_id, it must be one the caller already owns —
        # otherwise a caller could overwrite another tenant's slot.
        if cabinet_id:
            _owned_cabinet(cabinet_id, user_id)

        logger.info("Upload: %s (%d bytes) | sheet=%s", filename, len(content), sheet_name)

        # ── POS file (Engine 3) ───────────────────────────────────────────────
        # Try the POS parser for .xls exports (the Aura/Debonairs format) and for
        # any file whose name signals a POS report, regardless of extension.
        pos_name_signals = (
            "pos", "item sales", "item_sales", "sales by category",
            "by category", "menu",
        )
        looks_like_pos = ext == "xls" or any(s in filename.lower() for s in pos_name_signals)
        if looks_like_pos:
            try:
                # run_engine3 reads the bytes itself and selects the correct
                # reader from the filename (xlrd for .xls, openpyxl otherwise) —
                # passing the filename is essential, otherwise .xls files were
                # read with openpyxl and failed ("File is not a zip file").
                e3_result = run_engine3(content, filename)
                gt = e3_result.get("grand_totals", {})
                # Only accept POS routing if it actually extracted sales — otherwise
                # fall through so a genuine financial workbook is handled by Engine 1.
                if not e3_result.get("top_items") or gt.get("gross_revenue", 0) <= 0:
                    raise ValueError("POS parse produced no sales data")
                # Operations intelligence (Engine 3) is a paid capability with no
                # free preview — enforce the tier before returning any of it.
                entitlements.require_feature_for_caller(user_id, "engine3")
                cab_id = cabinet_id or str(uuid.uuid4())
                _cabinet_put(cab_id, {
                    "name": filename,
                    "file_type": ext,
                    "engine": "engine3",
                    "sheets": ["Sheet1"],
                    "active_sheet": "Sheet1",
                    "content": content,
                    "analysis": e3_result,
                    "df_preview": e3_result.get("top_items", [])[:10],
                }, user_id)
                response = {
                    "success": True,
                    "engine": "engine3",
                    "cabinet_id": cab_id,
                    "filename": filename,
                    "sheets": ["Sheet1"],
                    "active_sheet": "Sheet1",
                    **e3_result,
                    # ── Frontend contract (store reads camelCase + flags) ──────
                    # Without these the Operations/POS UI stays locked and empty
                    # even though Engine 3 produced data.
                    "hasEngine3Data": True,
                    "engineFlags": {"e1": False, "e2": False, "e3": True},
                    "posGrandTotals": e3_result.get("grand_totals"),
                    "posBusinessName": e3_result.get("business_name"),
                    "posPeriod": e3_result.get("period"),
                    "topItems": e3_result.get("top_items", []),
                    "attachRates": e3_result.get("attach_rates"),
                    "menuGaps": e3_result.get("menu_gaps", []),
                    "opsIntelBrief": e3_result.get("ops_intel_brief", ""),
                }
                _remember_latest(user_id, x_business_id, x_acting_as, "engine3", cab_id, filename,
                                 {**_frontend_payload("engine3", e3_result, []),
                                  "posBusinessName": e3_result.get("business_name"),
                                  "posPeriod": e3_result.get("period")})
                return response
            except HTTPException:
                # A tier gate (402) is a real answer — don't fall through to E1.
                raise
            except Exception as e3_err:
                logger.warning("Engine3 parse failed, falling through: %s", e3_err)

        # ── Excel multi-sheet ─────────────────────────────────────────────────
        if ext in ("xlsx", "xlsm", "xls"):
            df, all_sheets, selected_sheet = _load_sheet(content, filename, sheet_name)
        elif ext == "csv":
            all_sheets = []
            selected_sheet = None
            # Multi-encoding fallback
            for enc in ("utf-8", "utf-8-sig", "latin-1", "cp1252"):
                try:
                    df = pd.read_csv(io.BytesIO(content), encoding=enc)
                    break
                except Exception:
                    continue
            else:
                raise ValueError("Could not decode CSV — try saving as UTF-8")
        else:
            raise ValueError(f"Unsupported file type: .{ext}")

        # ── Customer transactions (Engine 2) ──────────────────────────────────
        # Detect BEFORE the revenue/cost resolution below — customer files have
        # customer_id/date/amount/product columns and no cost column, so they
        # would otherwise fail with "Cannot find cost/expense column".
        if is_engine2_data(df):
            # Customer intelligence (Engine 2) is a paid capability with no free
            # preview — enforce the tier before running/returning any of it.
            entitlements.require_feature_for_caller(user_id, "engine2")
            sym_in = "K"
            e2_result = run_engine2(df, sym_in)
            cab_id = cabinet_id or str(uuid.uuid4())
            _cabinet_put(cab_id, {
                "name": filename,
                "file_type": ext,
                "engine": "engine2",
                "sheets": all_sheets or ["Sheet1"],
                "active_sheet": selected_sheet,
                "content": content,
                "analysis": e2_result,
                "df_json": df.to_json(orient="records"),
            }, user_id)
            response = {
                "success": True,
                "engine": "engine2",
                "cabinet_id": cab_id,
                "filename": filename,
                "sheets": all_sheets or ["Sheet1"],
                "active_sheet": selected_sheet,
                # Frontend contract (store reads camelCase + flags)
                "hasEngine2Data": True,
                "engineFlags": {"e1": False, "e2": True, "e3": False},
                "rfm": e2_result.get("rfm", []),
                "segments": e2_result.get("segments", []),
                "clvTiers": e2_result.get("clv_tiers", []),
                "retention": e2_result.get("retention"),
                "productsE2": e2_result.get("products", []),
                "basketPairs": e2_result.get("basket_pairs", []),
                "customerIntelBrief": e2_result.get("customer_intel_brief", ""),
            }
            _remember_latest(user_id, x_business_id, x_acting_as, "engine2", cab_id, filename,
                             _frontend_payload("engine2", e2_result, []))
            return response

        # ── Resolve columns ───────────────────────────────────────────────────
        rev_col, cost_col, month_col = _resolve_columns(df)

        # EVERY sheet, together. A workbook keeps one month per tab as often as
        # not, and reading the highest-scoring one showed the owner a fraction
        # of their own money and made them click through the rest — where four
        # tabs in six answered "no recognisable revenue column", because a cash
        # book does not have one.
        rolled_up = False
        rollup = _ledger_rollup(content, filename, only_sheet=sheet_name)
        if rollup["counted"] >= 3 and rollup["monthly"]:
            df = pd.DataFrame(rollup["monthly"])
            rev_col, cost_col, month_col = _resolve_columns(df)
            rolled_up = True
            logger.info("ledger rollup: %s rows over %s months across %s sheet(s)",
                        rollup["counted"], len(rollup["monthly"]), len(rollup["sheets"]))

        if rev_col is None or cost_col is None:
            raise ValueError(
                "This file does not hold a monthly summary, and AI-BOS could not find "
                "dated payments in it to add up either. It needs either month, revenue "
                "and cost columns, or a list of transactions with a date and an amount. "
                f"Columns found: {list(df.columns)}"
            )

        # ── Detect engine ─────────────────────────────────────────────────────
        engine_type = _detect_file_type(filename, df)

        # ── Monthly rows, Engine 1, read-fidelity manifest (SAFEGUARD L1) ─────
        built = _engine1_file_analysis(df, rev_col, cost_col, month_col)
        monthly_rows = built["monthly"]
        e1_result = built["analysis"]
        manifest = built["manifest"]
        breakdown = built["breakdown"]

        # ── Cabinet storage ───────────────────────────────────────────────────
        cab_id = cabinet_id or str(uuid.uuid4())
        _cabinet_put(cab_id, {
            "name": filename,
            "file_type": ext,
            "engine": engine_type,
            "sheets": all_sheets,
            "active_sheet": selected_sheet,
            "content": content,
            "columns": {
                "revenue": rev_col,
                "cost": cost_col,
                "month": month_col,
            },
            "analysis": e1_result,
            "monthly": monthly_rows,
            "manifest": manifest,
            "breakdown": breakdown,
            "df_json": df.to_json(orient="records"),
        }, user_id)

        logger.info(
            "Upload success → engine=%s | rev=%s | cost=%s | months=%d | cab=%s",
            engine_type, rev_col, cost_col, len(monthly_rows), cab_id,
        )

        return {
            "success": True,
            "engine": engine_type,
            # True when AI-BOS added a ledger up into months rather than reading a
            # summary, so the screen can say where the figures came from.
            "rolled_up_from_transactions": rolled_up,
            "odd_dates": _far_off_months([str(r.get("month")) for r in monthly_rows
                                          if r.get("month")]) if rolled_up else [],
            # Every sheet that contributed, so the owner can see nothing was left out.
            "sheets_read": rollup["sheets"] if rolled_up else [],
            "sheets_without_figures": rollup["skipped_sheets"] if rolled_up else [],
            "by_sheet": rollup["per_sheet"] if rolled_up else [],
            "by_payment_method": rollup["methods"] if rolled_up else {},
            "by_category": rollup["categories"] if rolled_up else {},
            "transactions_counted": rollup["counted"] if rolled_up else 0,
            "cabinet_id": cab_id,
            "filename": filename,
            "sheets": all_sheets,
            "active_sheet": selected_sheet,
            "columns_detected": {
                "revenue": rev_col,
                "cost": cost_col,
                "month": month_col,
            },
            "monthly": monthly_rows,
            "manifest": manifest,
            "breakdown": breakdown,
            "dataShape": manifest["data_shape"],
            **e1_result,
            # Unlock the Financial engine in the UI when monthly data exists.
            "engineFlags": {"e1": bool(monthly_rows), "e2": False, "e3": False},
        }

    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Upload error: %s\n%s", exc, traceback.format_exc())
        raise HTTPException(status_code=400, detail=str(exc))


# ══════════════════════════════════════════════════════════════════════════════
# SHEET SWITCH — Re-analyse with different sheet
# ══════════════════════════════════════════════════════════════════════════════

@app.post("/upload/switch-sheet")
def switch_sheet(cabinet_id: str = Query(...), sheet_name: str = Query(...),
                       user_id: str = Depends(require_user)):
    """Switch to a different sheet in a previously uploaded Excel file."""
    entry = _owned_cabinet(cabinet_id, user_id)
    content = entry.get("content")
    filename = entry.get("name", "upload.xlsx")

    content = cabinet_store.content_bytes(content)
    if not content:
        raise HTTPException(status_code=400, detail="File content not cached")
    if filename.rsplit(".", 1)[-1].lower() not in ("xlsx", "xlsm", "xls"):
        raise HTTPException(status_code=400, detail="Only a spreadsheet has more than one sheet.")

    try:
        df, all_sheets, selected = _load_sheet(content, filename, sheet_name)
    except Exception as exc:  # noqa: BLE001 — a corrupt or unreadable workbook is the caller's 400
        raise HTTPException(status_code=400, detail=f"Could not read that sheet: {type(exc).__name__}")
    rev_col, cost_col, month_col = _resolve_columns(df)

    # The same reader the whole file uses. A cash book has no column called
    # "revenue", and four tabs in six used to answer "no recognisable revenue
    # column" for figures that were perfectly readable — the owner was told
    # their own books were wrong.
    if rev_col is None or cost_col is None:
        rolled = _ledger_to_monthly(content, filename, only_sheet=sheet_name)
        if rolled is not None and not rolled.empty:
            df = rolled
            selected = sheet_name
            rev_col, cost_col, month_col = _resolve_columns(df)

    if rev_col is None or cost_col is None:
        raise HTTPException(
            status_code=400,
            detail=(f"There are no figures AI-BOS can add up on sheet '{sheet_name}'. "
                    "It needs either revenue and cost columns, or dated payments with "
                    f"an amount. Columns on this sheet: {list(df.columns)}"),
        )

    built = _engine1_file_analysis(df, rev_col, cost_col, month_col)
    monthly_rows, e1_result = built["monthly"], built["analysis"]

    # Update cabinet (+ re-persist so the sheet switch survives a deploy)
    entry.update({
        "active_sheet": selected,
        "columns": {"revenue": rev_col, "cost": cost_col, "month": month_col},
        "monthly": monthly_rows,
        "analysis": e1_result,
        "manifest": built["manifest"],
        "breakdown": built["breakdown"],
        "df_json": df.to_json(orient="records"),
    })
    CABINET[cabinet_id] = entry
    cabinet_store.persist(get_db(), cabinet_id, entry)

    return {
        "success": True,
        "cabinet_id": cabinet_id,
        "active_sheet": selected,
        "sheets": all_sheets,
        "columns_detected": {"revenue": rev_col, "cost": cost_col, "month": month_col},
        "monthly": monthly_rows,
        "manifest": built["manifest"],
        "breakdown": built["breakdown"],
        "dataShape": built["manifest"]["data_shape"],
        **e1_result,
        "engineFlags": {"e1": bool(monthly_rows), "e2": False, "e3": False},
    }


# ══════════════════════════════════════════════════════════════════════════════
# ADAPTIVE FUNCTION GOVERNANCE — propose new functions from a file (SAFEGUARD L2)
# Generates + sandboxes + critiques candidate metrics. Returns DATA only; nothing
# is applied. The owner reviews/approves in the frontend before implementation.
# ══════════════════════════════════════════════════════════════════════════════

@app.post("/propose")
def propose(cabinet_id: str = Query(...), user_id: str = Depends(require_user)):
    entry = _owned_cabinet(cabinet_id, user_id)
    manifest = entry.get("manifest")
    df_json = entry.get("df_json")
    if not df_json or not manifest:
        raise HTTPException(status_code=400, detail="This file has no analysable tabular data to propose from")
    try:
        df = pd.read_json(io.StringIO(df_json), orient="records")
    except Exception:
        df = pd.read_json(df_json, orient="records")
    try:
        result = generate_proposals(df, manifest, use_llm=True)
    except Exception as exc:
        logger.error("Proposal generation failed: %s\n%s", exc, traceback.format_exc())
        raise HTTPException(status_code=400, detail=str(exc))
    logger.info("Proposals for %s → %d (%d passed)", cabinet_id,
                len(result["proposals"]), result["passed_count"])
    return {"success": True, "cabinet_id": cabinet_id, **result}


class ComputeRequest(BaseModel):
    metrics: List[Dict[str, Any]]   # [{ "name": str, "formula": str }]


@app.post("/compute-metrics")
def compute_metrics(req: ComputeRequest, cabinet_id: str = Query(...),
                          user_id: str = Depends(require_user)):
    """Compute APPROVED metric formulas against a file, via the same safe sandbox
    used to critique them (AST-whitelisted, empty builtins). Returns values only —
    no formula here can run arbitrary code."""
    entry = _owned_cabinet(cabinet_id, user_id)
    df_json = entry.get("df_json")
    if not df_json:
        raise HTTPException(status_code=400, detail="No tabular data for this file")
    try:
        df = pd.read_json(io.StringIO(df_json), orient="records")
    except Exception:
        df = pd.read_json(df_json, orient="records")

    from extensions import _numeric_tokens, safe_eval, critique  # isolated module
    token_map, arrays = _numeric_tokens(df)
    results = []
    for m in req.metrics[:50]:
        name = str(m.get("name", "metric"))
        formula = str(m.get("formula", ""))
        inputs = m.get("inputs") if isinstance(m.get("inputs"), list) else []
        # Re-critique at COMPUTE time too — even an approved metric is re-screened
        # so a previously-let-through degenerate formula never displays a bogus value.
        crit = critique(formula, inputs, token_map, arrays)
        if not crit["passed"]:
            results.append({"name": name, "ok": False, "error": crit["critic_notes"][:140]})
            continue
        try:
            val = safe_eval(formula, arrays)
            num = float(val) if np.isscalar(val) else float(np.nanmean(np.asarray(val, dtype=float)))
            results.append({"name": name, "value": round(num, 4), "ok": bool(np.isfinite(num))})
        except Exception as e:  # noqa: BLE001 — sandbox failures are per-metric, never fatal
            results.append({"name": name, "ok": False, "error": str(e)[:120]})
    return {"cabinet_id": cabinet_id, "results": results}


# ══════════════════════════════════════════════════════════════════════════════
# CABINET ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/cabinet")
def list_cabinet(user_id: str = Depends(require_user)):
    """List the CALLER'S files only — never any other tenant's. The durable
    metadata table is authoritative (survives deploys); memory fills in
    anything persisted before migration 0020 or while Storage is down."""
    items, seen = [], set()
    rows = cabinet_store.list_rows(get_db(), user_id)
    for r in rows or []:
        seen.add(r["id"])
        items.append({
            "id": r["id"],
            "name": r.get("name"),
            "file_type": r.get("file_type"),
            "engine": r.get("engine"),
            "sheets": r.get("sheets") or [],
            "active_sheet": r.get("active_sheet"),
        })
    for cab_id, entry in CABINET.items():
        if entry.get("user_id") != user_id or cab_id in seen:
            continue
        items.append({
            "id": cab_id,
            "name": entry.get("name"),
            "file_type": entry.get("file_type"),
            "engine": entry.get("engine"),
            "sheets": entry.get("sheets", []),
            "active_sheet": entry.get("active_sheet"),
        })
    return {"cabinet": items}


def _frontend_payload(engine: str, analysis: Dict[str, Any], monthly: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Map a stored engine analysis to the camelCase contract the frontend store
    reads, so cabinet loads populate the same way a fresh upload does."""
    a = analysis or {}
    if engine == "engine3":
        return {
            "hasEngine3Data": True,
            "engineFlags": {"e1": False, "e2": False, "e3": True},
            "posGrandTotals": a.get("grand_totals"),
            "posBusinessName": a.get("business_name"),
            "posPeriod": a.get("period"),
            "categories": a.get("categories", []),
            "topItems": a.get("top_items", []),
            "benchmarks": a.get("benchmarks", []),
            "menuGaps": a.get("menu_gaps", []),
            "attachRates": a.get("attach_rates"),
            "opsIntelBrief": a.get("ops_intel_brief", ""),
        }
    if engine == "engine2":
        return {
            "hasEngine2Data": True,
            "engineFlags": {"e1": False, "e2": True, "e3": False},
            "rfm": a.get("rfm", []),
            "segments": a.get("segments", []),
            "clvTiers": a.get("clv_tiers", []),
            "retention": a.get("retention"),
            "productsE2": a.get("products", []),
            "basketPairs": a.get("basket_pairs", []),
            "customerIntelBrief": a.get("customer_intel_brief", ""),
        }
    # engine1 — frontend derives kpi/health from monthly; analysis carries
    # forecast/anomalies/variance/breakeven/cashflow.
    return {
        "engineFlags": {"e1": bool(monthly), "e2": False, "e3": False},
        "monthly": monthly,
        **a,
    }


@app.get("/cabinet/{cabinet_id}")
def get_cabinet_entry(cabinet_id: str, user_id: str = Depends(require_user)):
    """Load one of the caller's own files from the cabinet."""
    entry = _owned_cabinet(cabinet_id, user_id)
    engine = entry.get("engine", "engine1")
    return {
        "success": True,
        "cabinet_id": cabinet_id,
        "filename": entry.get("name"),
        "sheets": entry.get("sheets", []),
        "active_sheet": entry.get("active_sheet"),
        "engine": engine,
        **_frontend_payload(engine, entry.get("analysis") or {}, entry.get("monthly", [])),
    }


def _latest_from_cabinet(db, ctx: "membership.Context", engine: str) -> Optional[Dict[str, Any]]:
    """A file uploaded before /analysis/latest existed: the newest file of this
    engine in the owner's own cabinet. Only for the owner's default books,
    since those files carry no business; the result is remembered so the next
    visit is a single read."""
    try:
        if ctx.actor != ctx.tenant:
            return None
        default = businesses_api.default_business_id(db, ctx.tenant)
        if default is not None and ctx.business_id not in (None, default):
            return None
        rows = cabinet_store.list_rows(db, ctx.tenant) or []
        ids = [r["id"] for r in rows if r.get("engine") == engine]
        ids += [cid for cid, e in CABINET.items()
                if e.get("user_id") == ctx.tenant and e.get("engine") == engine and cid not in ids]
        for cid in ids[:3]:
            try:
                entry = _owned_cabinet(cid, ctx.tenant)
            except HTTPException:
                continue
            analysis = entry.get("analysis") or {}
            payload = _frontend_payload(engine, analysis, [])
            if engine == "engine3" and not payload.get("posGrandTotals"):
                continue
            from datetime import datetime, timezone
            value = {"at": datetime.now(timezone.utc).isoformat(), "cabinet_id": cid,
                     "filename": entry.get("name"), "payload": _plain_json(payload)}
            memory.remember(db, ctx.tenant, _LATEST_KIND, _latest_key(engine, ctx.business_id), value)
            return value
    except Exception as exc:  # noqa: BLE001
        logger.info("latest %s from cabinet failed: %s", engine, exc)
    return None


@app.get("/analysis/latest")
def latest_analysis(ctx: membership.Context = Depends(membership.require_context)):
    """The latest till (Engine 3) and customer (Engine 2) analysis for the
    business on screen, so those reports open with the owner's figures on
    every visit and every device, not only in the tab that uploaded the file.
    {"engine3": {at, cabinet_id, filename, payload} | null, "engine2": ...}"""
    db = get_db()
    out: Dict[str, Any] = {"engine3": None, "engine2": None}
    if db is None:
        return out
    for engine in ("engine3", "engine2"):
        value = memory.recall(db, ctx.tenant, _LATEST_KIND, _latest_key(engine, ctx.business_id))
        if value is None:
            value = _latest_from_cabinet(db, ctx, engine)
        # {"cleared": true} is Start fresh: these books were wiped, so the old
        # file in the cabinet must not bring its figures back, and the app
        # must not bring back its own copy either. It is passed on as is.
        out[engine] = {"cleared": True} if value and value.get("cleared") else (value or None)
    return out


class LatestAnalysisIn(BaseModel):
    engine: str
    filename: Optional[str] = None
    payload: Dict[str, Any]


@app.post("/analysis/latest")
def save_latest_analysis(req: LatestAnalysisIn,
                         ctx: membership.Context = Depends(membership.require_write)):
    """The app hands back a till or customer analysis this server no longer
    has (a file analysed before /analysis/latest, while the cabinet's storage
    was not keeping copies). Kept as the business's latest so every device
    gets it. Never replaces a newer one or undoes Start fresh."""
    if req.engine not in ("engine3", "engine2"):
        raise HTTPException(status_code=400, detail="engine must be engine3 or engine2.")
    if len(json.dumps(req.payload, default=str)) > 2_000_000:
        raise HTTPException(status_code=413, detail="That analysis is too large to keep.")
    if req.engine == "engine3" and not req.payload.get("posGrandTotals"):
        raise HTTPException(status_code=400, detail="A till analysis needs its totals.")
    db = _require_db()
    key = _latest_key(req.engine, ctx.business_id)
    if memory.recall(db, ctx.tenant, _LATEST_KIND, key):
        return {"ok": True, "kept": False}            # the server's own copy, or a reset, wins
    from datetime import datetime, timezone
    memory.remember(db, ctx.tenant, _LATEST_KIND, key, {
        "at": datetime.now(timezone.utc).isoformat(), "cabinet_id": None,
        "filename": (req.filename or "")[:200], "from_device": True,
        "payload": _plain_json(req.payload),
    })
    return {"ok": True, "kept": True}


@app.delete("/cabinet/{cabinet_id}")
def delete_cabinet_entry(cabinet_id: str, user_id: str = Depends(require_user)):
    """Remove one of the caller's own files from the cabinet."""
    _owned_cabinet(cabinet_id, user_id)   # 404 if missing or not owned
    CABINET.pop(cabinet_id, None)
    cabinet_store.delete(get_db(), cabinet_id, user_id)
    return {"success": True, "deleted": cabinet_id}


# ══════════════════════════════════════════════════════════════════════════════
# DATA STUDIO — Formula computation
# ══════════════════════════════════════════════════════════════════════════════

class StudioRequest(BaseModel):
    cabinet_id: Optional[str] = None
    formula: str                      # Excel-like formula or AI prompt
    column_context: Optional[Dict[str, List[float]]] = None  # name → values
    ai_mode: bool = False             # True = use AI to interpret natural language


# The data studio's AI mode reaches the same paid model as the chat. It had no
# plan check, no size cap and no throttle, so any signed-in account (and email
# sign-up is open) could run unlimited prompts of any size on the platform's
# bill. It now counts against the same free allowance as the chat, is
# throttled, and sends a bounded prompt.
def _charge_ai_question(user_id: str, x_acting_as: Optional[str], qid: Optional[str] = None):
    """The ONE gate on the paid AI model. None when the plan includes it, else
    how many free questions are left today after this one; raises 402 when none.

    AI CFO chat is a paid capability, but Free gets a daily taster (audit #24):
    3 questions a day, counted server-side. Exhausted or uncountable: the paid
    gate stands. Chat and the data studio's AI mode both charge here, so the
    allowance is one allowance and neither keeps its own copy of the rules.
    """
    try:
        entitlements.require_feature_for_caller(user_id, "ai_chat", x_acting_as)
    except HTTPException as gate:
        # Counted against the BUSINESS, not the person: three free questions a
        # day is an allowance for the account, and inviting staff must not
        # multiply it.
        allowed, used = entitlements.chat_taster(
            get_db(), entitlements.paying_account(user_id, x_acting_as), qid=qid)
        if not allowed:
            # SPENT is not the same as FORBIDDEN. "The AI CFO chat is a Pro
            # feature" reads as a lie to someone who just asked three questions,
            # so say what actually happened. used==0 means we couldn't count them
            # at all (deny-safe on infra failure) — there the plain gate stands.
            if used >= entitlements.CHAT_TASTER_PER_DAY:
                raise HTTPException(
                    status_code=402,
                    detail=f"That's all {entitlements.CHAT_TASTER_PER_DAY} of your free "
                           "questions for today — they reset overnight. Pro makes them unlimited.",
                ) from gate
            raise gate
        _note_ai_question(user_id, x_acting_as, qid)
        return entitlements.CHAT_TASTER_PER_DAY - used
    _note_ai_question(user_id, x_acting_as, qid)
    return None


def _note_ai_question(user_id: str, x_acting_as: Optional[str], qid: Optional[str]) -> None:
    """Count the question in the day's shared allowance (ai_questions.py). Never raises."""
    try:
        ai_questions.note(get_db(), entitlements.paying_account(user_id, x_acting_as), qid)
    except Exception as e:  # noqa: BLE001 — a count must never stop the answer
        logger.warning("ai question not counted: %s", e)


@app.get("/ai/questions-left")
def ai_questions_left(user_id: str = Depends(rate_limit.limiter("ai_left", 60, 60)),
                      x_acting_as: Optional[str] = Header(default=None)):
    """AI questions left today: across everyone on AI-BOS (the shared daily
    allowance, ai_questions.py) and, for an account without the paid chat, its
    own free ones. The ring in the chat and beside the talking sphere reads it.
    Counts only: it never asks the AI."""
    db = get_db()
    out = ai_questions.questions_left(db)
    own = None
    try:
        entitlements.require_feature_for_caller(user_id, "ai_chat", x_acting_as)
    except HTTPException:
        used = entitlements.chat_taster_used(db, entitlements.paying_account(user_id, x_acting_as))
        own = max(0, entitlements.CHAT_TASTER_PER_DAY - used) if used is not None else 0
    return {"ok": True, **out, "own_left": own,
            "own_per_day": entitlements.CHAT_TASTER_PER_DAY if own is not None else None}


_STUDIO_FORMULA_MAX = 500
_STUDIO_CONTEXT_MAX = 6000


@app.post("/data-studio/compute")
def data_studio_compute(req: StudioRequest,
                        user_id: str = Depends(rate_limit.limiter("studio", 60, 60)),
                        x_acting_as: Optional[str] = Header(default=None)):
    """
    Compute Excel-like formulas or AI-powered analysis.
    Supports: SUM, AVG, MAX, MIN, COUNT, IF, GROWTH, FORECAST, custom AI formulas.
    """
    formula = req.formula.strip()
    data: Dict[str, List[float]] = req.column_context or {}

    # Load data from cabinet if provided — only the caller's own file.
    # Honesty gate (SAFEGUARD §0.1): when the cabinet file is cross-sectional its
    # "monthly" rows are ITEMS, not periods — time-based formulas over columns
    # sourced from it would fabricate a trend, so they are blocked below.
    no_time_axis_cols: set = set()
    if req.cabinet_id:
        entry = _owned_cabinet(req.cabinet_id, user_id)
        monthly = entry.get("monthly", [])
        if monthly:
            data.setdefault("revenue", [m["revenue"] for m in monthly])
            data.setdefault("costs", [m["costs"] for m in monthly])
            data.setdefault("profit", [m["profit"] for m in monthly])
            data.setdefault("margin", [m["margin"] for m in monthly])
        if (entry.get("manifest") or {}).get("data_shape") == "cross_sectional":
            no_time_axis_cols = {"revenue", "costs", "profit", "margin"} - {
                k.lower().strip() for k in (req.column_context or {})
            }

    # ── AI formula mode ───────────────────────────────────────────────────────
    if req.ai_mode or formula.upper().startswith("AI:"):
        if not llm.configured():
            raise HTTPException(status_code=503, detail=llm.not_configured_message())
        _charge_ai_question(user_id, x_acting_as)

        clean_formula = (formula[3:].strip() if formula.upper().startswith("AI:") else formula)[:_STUDIO_FORMULA_MAX]
        context_str = "\n".join(
            f"{k}: {v}" for k, v in data.items()
        )[:_STUDIO_CONTEXT_MAX]
        prompt = (
            f"You are a financial analyst. Given this data:\n{context_str}\n\n"
            f"Compute or explain: {clean_formula}\n\n"
            "Return JSON with keys: result (the computed value or explanation), "
            "formula_used (what formula/method you applied), insight (one-line business insight). "
            "JSON only, no markdown."
        )

        try:
            client = llm.client()
            resp = llm.chat_create(
                client,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=500,
                temperature=0.1,
            )
            raw = resp.choices[0].message.content.strip()
            # Strip markdown if present
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[1].rsplit("```", 1)[0]
            result = json.loads(raw)
            return {"success": True, "mode": "ai", **result}
        except json.JSONDecodeError:
            return {"success": True, "mode": "ai", "result": raw, "formula_used": formula}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"AI formula error: {exc}")

    # ── Built-in formula engine ───────────────────────────────────────────────
    formula_up = formula.upper()

    def get_col(name: str) -> List[float]:
        key = name.lower().strip()
        for k, v in data.items():
            if k.lower() == key:
                return [float(x) for x in v if x is not None]
        raise ValueError(f"Column '{name}' not found. Available: {list(data.keys())}")

    def require_time_axis(col: str, fn: str) -> None:
        if col.lower().strip() in no_time_axis_cols:
            raise ValueError(
                f"{fn} needs a time axis — this file has no date/period column, so its "
                "rows are items, not periods. Add a Month/Date column to unlock trends."
            )

    try:
        result = None
        formula_used = formula

        if formula_up.startswith("SUM("):
            col = formula[4:-1].strip()
            vals = get_col(col)
            result = round(sum(vals), 2)

        elif formula_up.startswith("AVG(") or formula_up.startswith("AVERAGE("):
            col = formula.split("(", 1)[1][:-1].strip()
            vals = get_col(col)
            result = round(sum(vals) / len(vals), 2) if vals else 0

        elif formula_up.startswith("MAX("):
            col = formula[4:-1].strip()
            vals = get_col(col)
            result = max(vals) if vals else 0

        elif formula_up.startswith("MIN("):
            col = formula[4:-1].strip()
            vals = get_col(col)
            result = min(vals) if vals else 0

        elif formula_up.startswith("COUNT("):
            col = formula[6:-1].strip()
            vals = get_col(col)
            result = len([v for v in vals if v != 0])

        elif formula_up.startswith("GROWTH("):
            col = formula[7:-1].strip()
            require_time_axis(col, "GROWTH()")
            vals = get_col(col)
            if len(vals) >= 2 and vals[0]:
                result = round(((vals[-1] - vals[0]) / vals[0]) * 100, 2)
                formula_used = f"GROWTH({col}) = ({vals[-1]:.0f} - {vals[0]:.0f}) / {vals[0]:.0f} × 100"
            else:
                result = 0
                formula_used = f"GROWTH({col}) — needs at least 2 periods with a non-zero start"

        elif formula_up.startswith("MARGIN("):
            # MARGIN(revenue, profit)
            args = formula[7:-1].split(",")
            rev_vals = get_col(args[0].strip())
            pft_vals = get_col(args[1].strip())
            margins = [
                round((p / r * 100), 2) if r else 0
                for r, p in zip(rev_vals, pft_vals)
            ]
            result = margins
            formula_used = f"MARGIN = profit / revenue × 100"

        elif formula_up.startswith("FORECAST("):
            col = formula[9:-1].strip()
            require_time_axis(col, "FORECAST()")
            vals = get_col(col)
            if len(vals) >= 2:
                x = list(range(len(vals)))
                coeffs = np.polyfit(x, vals, 1)
                next_val = round(float(np.polyval(coeffs, len(vals))), 2)
                result = next_val
                formula_used = f"FORECAST({col}) — linear regression next period"
            else:
                result = vals[-1] if vals else 0

        elif formula_up.startswith("BREAKEVEN("):
            # BREAKEVEN(fixed_costs, variable_cost_ratio, price)
            args = [a.strip() for a in formula[10:-1].split(",")]
            if args[0].replace(".", "").isdigit():
                fixed = float(args[0])
            else:
                fixed_vals = get_col(args[0])
                if not fixed_vals:
                    raise ValueError(f"BREAKEVEN: column '{args[0]}' has no values.")
                fixed = fixed_vals[0]
            vcr = float(args[1]) if len(args) > 1 else 0.6
            if not (0 <= vcr < 1):
                raise ValueError(
                    "BREAKEVEN: variable cost ratio must be a fraction between 0 and 1 (e.g. 0.6)."
                )
            result = round(fixed / (1 - vcr), 2)
            formula_used = f"BREAKEVEN = Fixed Costs / (1 - Variable Cost Ratio)"

        elif formula_up.startswith("YOY("):
            col = formula[4:-1].strip()
            require_time_axis(col, "YOY()")
            vals = get_col(col)
            if len(vals) >= 13:
                yoy = [
                    round(((vals[i] - vals[i - 12]) / vals[i - 12]) * 100, 2)
                    if vals[i - 12] else 0
                    for i in range(12, len(vals))
                ]
                result = yoy
            else:
                result = None
            formula_used = f"YOY({col}) = (current - prior year) / prior year × 100"

        else:
            raise ValueError(
                f"Unknown formula: {formula}. "
                "Supported: SUM, AVG, MAX, MIN, COUNT, GROWTH, MARGIN, FORECAST, BREAKEVEN, YOY, AI:"
            )

        return {
            "success": True,
            "mode": "formula",
            "formula": formula,
            "formula_used": formula_used,
            "result": result,
        }

    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/data-studio/schema/{cabinet_id}")
def data_studio_schema(cabinet_id: str, user_id: str = Depends(require_user)):
    """Return available columns/series for formula building (caller's file only)."""
    entry = _owned_cabinet(cabinet_id, user_id)
    monthly = entry.get("monthly", [])
    if not monthly:
        return {"columns": []}
    sample = monthly[0]
    columns = [
        {"name": k, "type": "number", "values": [m.get(k) for m in monthly]}
        for k in sample.keys()
        if k != "sort_key"
    ]
    return {
        "cabinet_id": cabinet_id,
        "filename": entry.get("name"),
        "columns": columns,
        "row_count": len(monthly),
    }


# ══════════════════════════════════════════════════════════════════════════════
# AI CFO CHAT — GROQ
# ══════════════════════════════════════════════════════════════════════════════

class ChatRequest(BaseModel):
    """Accepts BOTH the live frontend contract and the legacy contract.

    Frontend (AICFOChat.tsx) sends: { message, user_id, context }
    Legacy / data-studio sends:     { messages: [...], cabinet_id }
    All fields optional so neither shape triggers a 422 validation error.
    """
    # Live frontend shape
    message: Optional[str] = None
    user_id: Optional[str] = None
    context: Optional[Dict[str, Any]] = None
    # One id per QUESTION the owner typed, not per HTTP request. The client
    # tries /chat/stream and falls back to /chat on any streaming failure, so a
    # single question reaches this server twice — without this the free taster
    # was charged both times and 3 questions/day became 1 or 2 (audit #24).
    qid: Optional[str] = None
    # True when the owner is talking (Talk mode), so a job is logged as spoken.
    talk: Optional[bool] = None
    # Legacy shape
    messages: Optional[List[Dict[str, str]]] = None
    cabinet_id: Optional[str] = None


def _context_to_text(ctx: Dict[str, Any]) -> str:
    """Turn the frontend's context object into a readable CFO briefing string."""
    if not ctx:
        return ""
    lines = ["=== CURRENT BUSINESS SNAPSHOT (from the live dashboard) ==="]
    sym = ctx.get("currency_symbol") or "K"

    # Nothing recorded yet. The frontend states this outright via has_data, and
    # we MUST pass it on: this header renders even for an empty account, so
    # without these lines the model is handed a "snapshot" with nothing under it
    # and left to guess what it's looking at. (The `if not injected` branch below
    # never fires for a live client — the header alone makes ctx_text truthy.)
    # Saying the empty state out loud is what lets the chat answer a brand-new
    # owner conversationally instead of the client refusing to call it at all.
    if ctx.get("has_data") is False:
        lines.append("")
        lines.append(
            "THIS OWNER HAS RECORDED NO BUSINESS DATA YET. There are no figures "
            "for this business and your tools will come back empty — that is "
            "expected, not an error."
        )
        lines.append(
            "Do NOT state, estimate or invent ANY figure about their business, "
            "and do not imply you can see one. Otherwise answer the question "
            "normally — general business and finance questions are fair game, "
            "and so is ordinary conversation. When they want their own numbers, "
            "the way to get them is the Record page (say what happened in plain "
            "words) or a CSV/Excel upload on Overview."
        )
        return "\n".join(lines)

    # The period the owner picked on the page they are looking at (UI/UX audit
    # 2026-10 C6): "why" questions without dates of their own mean this period.
    period = ctx.get("period_on_screen")
    if isinstance(period, dict) and period.get("from") and period.get("to"):
        lines.append(
            f"The owner is looking at {period.get('label') or 'a chosen period'} "
            f"({period['from']} to {period['to']}) on {period.get('page') or 'a page'}. "
            "When a question does not name its own dates, answer for this period and say so.")

    # Frontend sends the P&L under "pnl"; also accept "kpi" for safety.
    kpi = ctx.get("pnl") or ctx.get("kpi") or {}
    if kpi:
        tr = kpi.get("total_revenue", 0)
        tc = kpi.get("total_costs", 0)
        tp = kpi.get("total_profit", 0)
        am = kpi.get("avg_margin", 0)
        try:
            lines.append(f"Total Revenue: {sym}{float(tr):,.0f}")
            lines.append(f"Total Costs:   {sym}{float(tc):,.0f}")
            lines.append(f"Total Profit:  {sym}{float(tp):,.0f}")
            lines.append(f"Avg Margin:    {float(am):.1f}%")
        except Exception:
            pass

    if "health_score" in ctx:
        lines.append(f"Health Score:  {ctx.get('health_score', 0)}/100 ({ctx.get('health_label','')})")

    monthly = ctx.get("monthly") or []
    if monthly:
        lines.append("")
        lines.append("Monthly performance:")
        for m in monthly[:24]:
            mn = m.get("Month") or m.get("month") or "?"
            rv = m.get("Revenue") or m.get("revenue") or 0
            cs = m.get("Costs") or m.get("costs") or 0
            try:
                lines.append(f"  {mn}: revenue {sym}{float(rv):,.0f} | costs {sym}{float(cs):,.0f} | profit {sym}{float(rv)-float(cs):,.0f}")
            except Exception:
                lines.append(f"  {mn}: revenue {rv} | costs {cs}")

    alerts = ctx.get("alerts") or []
    if alerts:
        lines.append("")
        lines.append(f"Active alerts ({len(alerts)}):")
        for a in alerts[:8]:
            if isinstance(a, dict):
                lines.append(f"  - [{a.get('severity','info')}] {a.get('title','')}: {a.get('description','')}")

    # ── Engine 2 · Customer Intelligence ──────────────────────────────────────
    cust = ctx.get("customer") or {}
    if cust:
        lines.append("")
        lines.append("CUSTOMER INTELLIGENCE (Engine 2):")
        lines.append(
            f"  Customers: {cust.get('total_customers', 0)} | "
            f"Champions: {cust.get('champions', 0)} | "
            f"High churn risk: {cust.get('high_churn', 0)} | "
            f"Retention: {float(cust.get('retention_rate', 0) or 0):.0f}%"
        )
        for s in (cust.get("segments") or [])[:8]:
            if isinstance(s, dict):
                lines.append(
                    f"  - Segment {s.get('segment','?')}: {s.get('count',0)} customers, "
                    f"avg spend {sym}{float(s.get('avg_spend',0) or 0):,.0f}"
                )
        top_cust = cust.get("top_customers") or []
        if top_cust:
            lines.append("  Top customers by CLV:")
            for c in top_cust[:5]:
                if isinstance(c, dict):
                    lines.append(
                        f"    {c.get('id','?')}: CLV {sym}{float(c.get('clv',0) or 0):,.0f} "
                        f"({c.get('segment','?')}, churn risk {c.get('churn_risk',0)})"
                    )

    # ── Engine 3 · Operations / POS ───────────────────────────────────────────
    ops = ctx.get("operations") or {}
    if ops:
        n_cats = len(ops.get("categories") or [])
        n_items = len(ops.get("top_items") or [])
        period_txt = str(ops.get("period") or "").strip() or "the uploaded period"
        lines.append("")
        lines.append("OPERATIONS / POS (Engine 3):")
        if ops.get("business_name"):
            lines.append(f"  Business: {ops['business_name']}")
        lines.append(f"  Reporting period: {period_txt}")
        lines.append(
            f"  This is point-in-time POS sales covering ONLY that period — across "
            f"{n_cats} categories and {n_items} top items. It is NOT monthly or "
            f"time-series data; never describe it as 'months'. Quote the period as given."
        )
        gt = ops.get("grand_totals") or {}
        if gt:
            lines.append(
                f"  Gross revenue {sym}{float(gt.get('gross_revenue',0) or 0):,.0f} | "
                f"Net {sym}{float(gt.get('net_revenue',0) or 0):,.0f} | "
                f"Units sold {float(gt.get('units_sold',0) or 0):,.0f}"
            )
        for cat in (ops.get("categories") or [])[:10]:
            if isinstance(cat, dict):
                lines.append(
                    f"  - {cat.get('category','?')}: {sym}{float(cat.get('revenue',0) or 0):,.0f} "
                    f"({float(cat.get('units',0) or 0):,.0f} units, {cat.get('pct_of_total',0)}% of sales)"
                )
        top_items = ops.get("top_items") or []
        if top_items:
            lines.append("  Top items:")
            for it in top_items[:8]:
                if isinstance(it, dict):
                    lines.append(
                        f"    {it.get('name','?')} ({it.get('category','?')}): "
                        f"{float(it.get('units_sold',0) or 0):,.0f} units, "
                        f"{sym}{float(it.get('revenue',0) or 0):,.0f}"
                    )
        for b in (ops.get("benchmarks") or [])[:8]:
            if isinstance(b, dict):
                lines.append(
                    f"  Benchmark {b.get('label', b.get('metric','?'))}: "
                    f"actual {b.get('actual','?')} vs target {b.get('benchmark','?')} "
                    f"{b.get('unit','')} [{b.get('status','?')}]"
                )
        ar = ops.get("attach_rates") or {}
        if ar:
            lines.append(
                f"  Attach rates — drink: {ar.get('drink_attach_pct',0)}% | "
                f"side: {ar.get('side_attach_pct',0)}%"
            )

    # ── Per-item breakdown (item-level files, e.g. product/SKU rows) ───────────
    items = ctx.get("item_breakdown") or []
    if items:
        lines.append("")
        lines.append("PER-ITEM BREAKDOWN (by product/category — ranked by units sold "
                     "when available, else revenue):")
        for it in items[:20]:
            if isinstance(it, dict):
                u = it.get("units")
                units_txt = f"{float(u):,.0f} units · " if u is not None else ""
                lines.append(
                    f"  - {it.get('item','?')}: {units_txt}"
                    f"revenue {sym}{float(it.get('revenue',0) or 0):,.0f} | "
                    f"profit {sym}{float(it.get('profit',0) or 0):,.0f} | "
                    f"margin {float(it.get('margin',0) or 0):.1f}%"
                )

    # ── Cross-engine intelligence ─────────────────────────────────────────────
    intel = ctx.get("intelligence") or {}
    if intel:
        scores = intel.get("scores") or {}
        if scores:
            lines.append("")
            lines.append(
                f"INTELLIGENCE SCORES — Overall {scores.get('overall_score','?')}/100 "
                f"({scores.get('overall_label','')}): "
                f"Financial {scores.get('e1_score','?')}, "
                f"Customer {scores.get('e2_score','?')}, "
                f"Operations {scores.get('e3_score','?')}"
            )
        cins = intel.get("cross_insights") or []
        if cins:
            lines.append("Cross-engine insights:")
            for ci in cins[:5]:
                if isinstance(ci, dict):
                    lines.append(
                        f"  - [{ci.get('priority','')}] {ci.get('insight','')} "
                        f"→ {ci.get('action','')}"
                    )
        brief = intel.get("unified_brief")
        if brief:
            lines.append("Unified brief:")
            lines.append("  " + str(brief)[:1200])

    return "\n".join(lines)


# The legacy `messages` shape is the client's whole conversation, sent back
# every turn. It was trusted wholesale: any role, any length. A "system" turn
# there overrode the anti-fabrication rules above, a "tool" turn forged a lookup
# result, and an unbounded history ran up the provider bill. Only the owner's
# own words and the replies they were given come through, and not too many.
_CHAT_ROLES = ("user", "assistant")
_CHAT_MAX_TURNS = 30
_CHAT_MAX_CHARS = 8000
# How long the lookups may run before the model is asked to answer with what
# it has. Well inside every limit between the owner and this server, so an
# answer always arrives instead of a timeout.
_CHAT_BUDGET_SECONDS = float(os.environ.get("CHAT_TIME_BUDGET_SECONDS", "35"))
# A comment line sent while the model is thinking or a lookup is running, so
# nothing between the browser and here mistakes a quiet answer for a dead one.
_CHAT_HEARTBEAT_SECONDS = 8.0


def _clean_history(messages: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """The conversation as the model is sent it: turns that alternate, starting
    with the owner.

    The browser now sends the whole recent conversation (the chat's memory),
    and a real conversation does not always alternate: a question whose answer
    failed is followed by the owner asking again, and a long-press explanation
    is an answer nobody asked in words. Some providers refuse two turns from
    the same side in a row, or a conversation that opens with the assistant, so
    back-to-back turns are joined and a leading answer is dropped.
    """
    out: List[Dict[str, str]] = []
    for m in messages or []:
        if not isinstance(m, dict) or m.get("role") not in _CHAT_ROLES:
            continue
        content = m.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if out and out[-1]["role"] == m["role"]:
            # Keep the most recent words when a joined turn runs long.
            out[-1]["content"] = (out[-1]["content"] + "\n\n" + content)[-_CHAT_MAX_CHARS:]
        else:
            out.append({"role": m["role"], "content": content[:_CHAT_MAX_CHARS]})
    out = out[-_CHAT_MAX_TURNS:]
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


def _prepare_chat(req: "ChatRequest", user_id: str, x_business_id: Optional[str] = None,
                  x_acting_as: Optional[str] = None) -> dict:
    """
    Shared setup for /chat and /chat/stream (audit #21): the paid gate + free
    taster, the system prompt (context, currency, anti-fabrication), the tool
    prompt, the message list and the AI client. ONE place so the streaming
    and non-streaming paths can never drift apart.

    Returns {taster_note, system_prompt, tool_system, chat_messages, client,
    injected, db}. Raises HTTPException exactly as before.
    """
    # Checked BEFORE the taster is charged: without a key nothing can be
    # answered, and burning one of a Free owner's three daily questions on a
    # request the server was never going to serve is theft of the allowance.
    if not llm.configured():
        raise HTTPException(status_code=503, detail=llm.not_configured_message())

    # Live frontend: single `message`. Legacy: full `messages` array. Checked
    # before the taster too: an empty request must not cost a free question.
    chat_messages = _clean_history(req.messages) if req.messages else []
    if not chat_messages and req.message and req.message.strip():
        chat_messages = [{"role": "user", "content": req.message[:_CHAT_MAX_CHARS]}]
    if not chat_messages or chat_messages[-1]["role"] != "user":
        raise HTTPException(status_code=400, detail="No message provided.")

    taster_note = None
    remaining = _charge_ai_question(user_id, x_acting_as, qid=req.qid)
    if remaining is not None:
        taster_note = (
            "\n\n_(That was your last free question today — Pro makes this unlimited.)_"
            if remaining == 0 else
            f"\n\n_({remaining} free question{'s' if remaining != 1 else ''} left today.)_"
        )

    # The universal currency selector (lib/currency.ts) flows through the live
    # context as currency_symbol — the prompt must follow it, not assume Kwacha
    # (audit item 23). ZMW stays the default when unstated.
    ctx_sym = str((req.context or {}).get("currency_symbol") or "").strip()
    currency_line = (
        "Currency is ALWAYS Zambian Kwacha — symbol K, code ZMW. NEVER use $."
        if not ctx_sym or ctx_sym.upper() in ("K", "ZMW")
        else f"Currency: this business reports in '{ctx_sym}'. ALWAYS use '{ctx_sym}' "
             "exactly as given. NEVER substitute $, K or any other symbol."
    )
    system_parts = [
        "You are the AI CFO (Chief Financial Officer) for AI-BOS, "
        "a financial intelligence platform serving Zambian SMEs.",
        currency_line,
        "You are expert in Zambian business, economics, and SME finance.",
        "Be direct, insightful, and action-oriented. No fluff.",
        # The house style every AI-BOS screen follows, so the AI's own words
        # read like the rest of the product: plain words for an owner, not an
        # accountant, and two punctuation rules the owner holds absolutely.
        "Write in plain, simple words a busy shop owner reads at a glance. Say "
        "months as words ('September 2026'), never as codes like 2026-09. Never "
        "use the long dash (—) or a spaced en dash (–); use a full stop, comma or "
        "colon instead. Never put a comma before the word 'and'.",
        "You can see the conversation so far. Use it: when the owner says 'and "
        "July?' or 'what about him?', answer in the context of what came before "
        "instead of asking them to repeat themselves.",
        "NEVER fabricate a time range or data span. Describe the data only by the "
        "period/granularity actually given in the context. POS/operations data is "
        "point-in-time sales for its stated period — never call it 'months' or imply "
        "monthly/yearly history unless an explicit time-series with month rows is present. "
        "If the context gives a reporting period (e.g. '1st-7th March'), quote it verbatim.",
        # The statutory rules the payroll itself uses, so the chat and the
        # payslips can never give an owner two different answers.
        payroll_api.rules_for_ai(),
    ]

    injected = False
    if req.context:                                  # rich context from the live frontend
        ctx_text = _context_to_text(req.context)
        if ctx_text:
            system_parts.append("\n" + ctx_text)
            injected = True

    # Cabinet-backed context (legacy / data-studio) — caller's own file only,
    # read through the cache→Storage helper so it works after a deploy.
    cab_entry = None
    if not injected and req.cabinet_id:
        try:
            cab_entry = _owned_cabinet(req.cabinet_id, user_id)
        except HTTPException:
            cab_entry = None
    if cab_entry is not None:
        df_json = cab_entry.get("df_json")
        monthly_rows = cab_entry.get("monthly", [])
        df = pd.read_json(io.StringIO(df_json)) if df_json else (
            pd.DataFrame(monthly_rows) if monthly_rows else pd.DataFrame())
        system_parts.append("\n" + _build_ai_context(
            analysis=cab_entry.get("analysis", {}), monthly_rows=monthly_rows, df=df,
            filename=cab_entry.get("name", "uploaded file"),
            sheet_name=cab_entry.get("active_sheet"),
        ))
        injected = True

    if not injected:
        system_parts.append(
            "No business data is currently uploaded. "
            "Answer general Zambian business and finance questions, and invite "
            "the user to upload their financial data for specific analysis."
        )

    # Whose books the lookups read, and which lookups this person may use. The
    # tools used to read the CALLER's own id: invited staff got an empty
    # business, and an owner with two businesses got an answer about whichever
    # one the database returned first.
    ctx = membership.resolve_context(user_id, acting_as=x_acting_as)
    business_id = businesses_api.resolve_business_id(get_db(), ctx.tenant, x_business_id,
                                                     create=True)

    # What the owner told AI-BOS in the setup interview (interview.py), so the
    # answer is about THIS business: its normal month, its goals, its seasons.
    # Best-effort: '' when there is none or the table is not there yet.
    told = interview_api.briefing(get_db(), ctx.tenant, business_id)
    if told:
        system_parts.append("\n" + told)

    # Jobs (actions.py): the owner alone, on a plan with recording from the
    # chat. Everyone else keeps the lookups only.
    act = None
    if ctx.role == "owner":
        try:
            if entitlements.can_access(entitlements.tier_detail(ctx.tenant)["tier"], "chat_actions"):
                # ref: the question's own id, so the stream and its buffered
                # retry asking for the same job make one job, not two.
                act = {"actor": ctx.actor, "source": "talk" if req.talk else "chat", "ref": req.qid}
        except Exception as e:  # noqa: BLE001 - no plan read: lookups only, as before
            logger.info("chat: no jobs this time, the plan could not be read: %s", e)

    tool_system = "\n\n".join(system_parts + [
        "You have TOOLS over this business's real recorded data — the source of "
        "record. ALWAYS look figures up with a tool before stating them, and "
        "prefer tool results over any snapshot above when they disagree. "
        "CITE YOUR EVIDENCE: whenever you give a figure that came from "
        "query_events or investigate_month, name the specific events behind it — "
        "their dates and amounts — e.g. 'K1,860 across 3 fuel expenses (5 Jun "
        "K620, 15 Jun K620, 25 Jun K620)'. Never give a number without the "
        "records that back it. If the recorded data doesn't cover the question, "
        "say so plainly — never invent numbers.",
        actions_api.action_prompt() if act else
        "Your tools are read-only: to record something, point the owner at the "
        "Record page (or chat recording on Pro+).",
    ])

    return {
        "taster_note": taster_note,
        "system_prompt": "\n\n".join(system_parts),
        "tool_system": tool_system,
        "chat_messages": chat_messages,
        "client": llm.client(),
        "injected": injected,
        "db": get_db(),
        "tenant": ctx.tenant,
        "business_id": business_id,
        "allowed_tools": cfo_tools.tools_for_role(ctx.role),
        "act": act,
    }


def _safe_error(exc: Exception, limit: int = 240) -> str:
    """A provider error, short enough to show and with no credential left in it.

    Provider errors carry the request URL, and a URL can carry a key in its
    query string. Nothing here is meant to be secret, so strip anything that
    looks like one rather than trusting that it never happens.
    """
    text = " ".join(str(exc).split()) or exc.__class__.__name__
    text = re.sub(r"(?i)(key|token|secret|password)=[^&\s]+", '\\1=***', text)
    text = re.sub(r"(sk|gsk|AIza)[A-Za-z0-9_-]{8,}", "***", text)
    if len(text) > limit:
        text = text[:limit].rstrip() + "..."
    return text


def _with_heartbeat(frames, every: float = _CHAT_HEARTBEAT_SECONDS):
    """Relay SSE frames, with an opening frame at once and a comment line
    whenever nothing has been sent for `every` seconds.

    A question that needs lookups can be quiet for twenty seconds while the
    model thinks and the records are read. Browsers and the hosts in between
    treat a long silent response as a dead one; a comment line (": ...") is
    ignored by the reader and keeps the line visibly alive. The frames are
    produced on a worker thread so the silence can be measured at all.
    """
    import queue
    import threading

    q: "queue.Queue" = queue.Queue()
    done = object()

    def pump():
        try:
            for frame in frames:
                q.put(frame)
        except BaseException as exc:  # noqa: BLE001 — handed to the reader below
            q.put(("__error__", exc))
        finally:
            q.put(done)

    threading.Thread(target=pump, name="chat-stream", daemon=True).start()
    yield f"data: {json.dumps({'status': 'thinking'})}\n\n"
    while True:
        try:
            item = q.get(timeout=every)
        except queue.Empty:
            yield ": still working\n\n"
            continue
        if item is done:
            return
        if isinstance(item, tuple) and len(item) == 2 and item[0] == "__error__":
            raise item[1]
        yield item


@app.post("/chat/stream")
def chat_stream(req: ChatRequest, user_id: str = Depends(rate_limit.limiter("chat", 30, 60)),
                x_business_id: Optional[str] = Header(default=None),
                x_acting_as: Optional[str] = Header(default=None)):
    """
    The AI CFO, streamed (audit #21). Server-Sent Events: the answer arrives as
    the model writes it instead of after a 3–5s pause. Same gate, same tools,
    same citations as /chat — which stays as the non-streaming fallback for any
    client that can't stream.

    Frames: {"tool": name} · {"read": {"tool", "said", "ids"}} · {"t": "…"} ·
    {"done": true, "tools_used": [...], "ms": {...}}

    `ms` on the last frame says where the time went (setup, first word,
    whole answer), so a slow answer can be diagnosed from the browser.

    SETUP RUNS INSIDE THE STREAM. The gate, the plan lookup and the business
    lookup take a few seconds on a small server, and they used to run before
    the response began, so the browser heard nothing at all meanwhile and could
    not tell a slow start from a connection that never opened. Now the answer
    begins at once (an opening frame) and a refusal arrives as a frame:
    {"gate": 402 | 503 | 400, "detail": "..."}.
    """
    started = time.monotonic()
    deadline = started + _CHAT_BUDGET_SECONDS
    timing: Dict[str, float] = {}

    def _ms() -> Dict[str, int]:
        now = time.monotonic()
        first = timing.get("first_word")
        prepared = timing.get("prepared", now)
        return {"setup": int((prepared - started) * 1000),
                "first_word": int((first - started) * 1000) if first else None,
                "total": int((now - started) * 1000)}

    def events():
        try:
            prep = _prepare_chat(req, user_id, x_business_id, x_acting_as)
        except HTTPException as gate:
            yield f"data: {json.dumps({'gate': gate.status_code, 'detail': gate.detail})}\n\n"
            return
        timing["prepared"] = time.monotonic()
        db = prep["db"]
        taster_note = prep["taster_note"]
        try:
            if db is not None:
                for kind, data in cfo_tools.run_agent_loop_stream(
                    prep["client"], llm.chat_model(),
                    [{"role": "system", "content": prep["tool_system"]}, *prep["chat_messages"]],
                    db, prep["tenant"],
                    business_id=prep["business_id"], allowed=prep["allowed_tools"],
                    deadline=deadline, act=prep.get("act"),
                ):
                    if kind == "token":
                        timing.setdefault("first_word", time.monotonic())
                        yield f"data: {json.dumps({'t': data})}\n\n"
                    elif kind == "tool":
                        yield f"data: {json.dumps({'tool': data})}\n\n"
                    elif kind == "read":
                        yield f"data: {json.dumps({'read': data}, default=str)}\n\n"
                    elif kind == "action":
                        yield f"data: {json.dumps({'action': data}, default=str)}\n\n"
                    elif kind == "done":
                        if taster_note:
                            yield f"data: {json.dumps({'t': taster_note})}\n\n"
                        yield f"data: {json.dumps({'done': True, **data, 'ms': _ms()})}\n\n"
                return

            # No persistence configured → single-shot, still streamed.
            stream = llm.chat_create(
                prep["client"],
                model=llm.chat_model(),
                messages=[{"role": "system", "content": prep["system_prompt"]}, *prep["chat_messages"]],
                max_tokens=1024, temperature=0.7, stream=True, **llm.reasoning_kwargs(),
            )
            for chunk in stream:
                choices = getattr(chunk, "choices", None) or []
                delta = getattr(choices[0], "delta", None) if choices else None
                text = getattr(delta, "content", None) if delta else None
                if text:
                    yield f"data: {json.dumps({'t': text})}\n\n"
            if taster_note:
                yield f"data: {json.dumps({'t': taster_note})}\n\n"
            yield f"data: {json.dumps({'done': True, 'tools_used': []})}\n\n"
        except Exception as exc:  # noqa: BLE001 — a mid-stream failure must be told, not hang
            logger.error("chat stream error: %s\n%s", exc, traceback.format_exc())
            # "Please try again" was advice for a problem retrying cannot fix.
            # Every message failed identically because the provider was refusing
            # the tool declarations, and the owner was told to do the one thing
            # guaranteed not to work. Say what actually went wrong.
            if llm.is_quota_error(exc):
                # retry:false — the browser's buffered fallback would only spend
                # another request against the same spent quota.
                yield f"data: {json.dumps({'error': llm.quota_message(exc), 'retry': False})}\n\n"
            elif llm.is_unavailable_error(exc):
                # The provider is not answering, and a second provider (if
                # any) failed too. The buffered retry would wait as long again
                # for the same silence.
                yield f"data: {json.dumps({'error': llm.UNAVAILABLE_MESSAGE, 'retry': False})}\n\n"
            else:
                detail = 'The answer stopped early. ' + _safe_error(exc)
                yield f"data: {json.dumps({'error': detail})}\n\n"

    return StreamingResponse(_with_heartbeat(events()), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",          # tell any proxy not to buffer us
        "Connection": "keep-alive",
    })


@app.post("/chat")
def chat(req: ChatRequest, user_id: str = Depends(rate_limit.limiter("chat", 30, 60)),
         x_business_id: Optional[str] = Header(default=None),
         x_acting_as: Optional[str] = Header(default=None)):
    """AI CFO Chat. The model comes from llm.chat_model(), so which provider
    and which model answers is configuration, not code.

    Returns BOTH "reply" (live frontend reads this) and "response" (legacy).

    Shares ALL setup with /chat/stream via _prepare_chat — the gate, the taster,
    the prompts and the tool instructions. This endpoint used to keep its own
    copy of every one of those, which is exactly how the two paths drift: a fix
    to one silently leaves the other behind.
    """
    try:
        prep = _prepare_chat(req, user_id, x_business_id, x_acting_as)
        taster_note = prep["taster_note"]
        injected = prep["injected"]
        chat_messages = prep["chat_messages"]
        client = prep["client"]
        db = prep["db"]

        # ── Primary path: tool loop over the REAL recorded data (audit #8) ────
        # The client-sent context stays as a hint; tools are the source of
        # record. Any loop failure falls back to the single-shot behaviour
        # below — the chat never degrades past what it was before tools.
        if db is not None:
            try:
                out = cfo_tools.run_agent_loop(
                    client, llm.chat_model(),
                    [{"role": "system", "content": prep["tool_system"]}, *chat_messages],
                    db, prep["tenant"],
                    business_id=prep["business_id"], allowed=prep["allowed_tools"],
                    deadline=time.monotonic() + _CHAT_BUDGET_SECONDS, act=prep.get("act"),
                )
                if (out.get("reply") or "").strip() or out.get("actions"):
                    reply = (out.get("reply") or "") + (taster_note or "")
                    return {
                        "reply": reply,
                        "response": reply,
                        "model": "AI-BOS Intelligence",
                        "context_injected": injected,
                        "tools_used": out["tools_used"],
                        "actions": out.get("actions") or [],
                    }
                logger.warning("chat tool-loop returned empty reply — using single-shot fallback")
            except Exception as exc:  # noqa: BLE001
                if llm.is_quota_error(exc):
                    raise HTTPException(status_code=503, detail=llm.quota_message(exc))
                if llm.is_unavailable_error(exc):
                    raise HTTPException(status_code=503, detail=llm.UNAVAILABLE_MESSAGE)
                logger.warning("chat tool-loop failed (%s) — using single-shot fallback", exc)

        completion = llm.chat_create(
            client,
            messages=[
                {"role": "system", "content": prep["system_prompt"]},
                *chat_messages,
            ],
            max_tokens=1024,
            temperature=0.7,
            stream=False,
            **llm.reasoning_kwargs(),
        )

        response_text = (completion.choices[0].message.content or "") + (taster_note or "")
        # Return BOTH keys so any frontend contract works
        return {
            "reply": response_text,
            "response": response_text,
            "model": "AI-BOS Intelligence",
            "context_injected": injected,
        }

    except HTTPException:
        raise
    except Exception as exc:
        if llm.is_quota_error(exc):
            raise HTTPException(status_code=503, detail=llm.quota_message(exc))
        if llm.is_unavailable_error(exc):
            raise HTTPException(status_code=503, detail=llm.UNAVAILABLE_MESSAGE)
        logger.error("Chat error: %s\n%s", exc, traceback.format_exc())
        raise HTTPException(
            status_code=500,
            detail=f"Chat error: {type(exc).__name__}: {str(exc)}"
        )


# ══════════════════════════════════════════════════════════════════════════════
# HEALTH
# ══════════════════════════════════════════════════════════════════════════════

# The highest migration this code needs in order to run correctly.
#
# The migration FILES live in the other repo (aibos/supabase/migrations/), so
# this number cannot be derived here — it is a declaration, and declarations
# drift. It used to be an inline literal in /health with nothing checking it
# against the migrations that actually exist, which is the same
# duplicated-knowledge shape as every tier bug in docs/AUDIT_VERIFICATION.
#
# It is now guarded from both sides:
#   aibos-api  test_schema_contract.py        — asserts this matches
#                                               schema_contract.json.
#   aibos      scripts/check_migration_contract.py — fetches that file and
#              asserts it equals the highest 00NN_*.sql actually on disk.
#
# Adding a migration = add the .sql in aibos, bump this AND
# schema_contract.json, push aibos-api first.
EXPECTS_MIGRATION = 50


# The commit each host injects, in the order we are likely to be on them.
# This used to read RAILWAY_GIT_COMMIT_SHA and nothing else, which was fine
# while Railway was the only host. It is not any more, and a build_sha that
# silently reads "dev" forever would quietly disable the one check that proves
# a deploy actually landed — the reason /health reports it at all.
_BUILD_SHA_VARS = (
    ("render", "RENDER_GIT_COMMIT"),
    ("railway", "RAILWAY_GIT_COMMIT_SHA"),
    ("fly", "FLY_MACHINE_VERSION"),
    ("koyeb", "KOYEB_GIT_SHA"),
    ("heroku", "SOURCE_VERSION"),
    ("vercel", "VERCEL_GIT_COMMIT_SHA"),
    # Set this by hand anywhere else, e.g. in a Dockerfile ARG.
    ("manual", "GIT_COMMIT_SHA"),
)


def _build_sha() -> str:
    for _, var in _BUILD_SHA_VARS:
        value = os.environ.get(var)
        if value:
            return value[:8]
    return "dev"


def _host_name() -> str:
    """Which platform this is running on, as far as it can tell. Useful when
    two hosts are briefly live at once during a move."""
    for name, var in _BUILD_SHA_VARS:
        if os.environ.get(var):
            return name
    return "local"


@app.get("/health")
def health():
    """Deploy-verification at a glance (audit #12/#106): build SHA + the
    highest migration the code expects, so a green /health after a deploy
    proves the NEW image is actually live (Railway pins the last good image
    on a crash, which used to look green while serving old code)."""
    ai_ready = llm.configured()
    dbh = db_health()
    _schema = schema_health()
    return {
        "status": "ok",
        "ai_configured": ai_ready,
        "ai_provider": llm.provider() or "none",
        "ai_model": llm.chat_model() if ai_ready else None,
        # When the AI last answered (and on which model) and last failed, in
        # categories only, so "the AI is not working" can be read here without
        # a sign-in (llm.last_outcome). Empty until the first question after a
        # restart.
        "ai_last": llm.last_outcome(),
        "cabinet_size": len(CABINET),
        "supabase_configured": supabase_enabled(),   # Evolution spine persistence
        # Whether the key in SUPABASE_SERVICE_KEY can actually SEE the database.
        # supabase_configured only proves the variables are non-empty; the anon
        # key put there by mistake also passes that check and then silently
        # returns nothing, which reads downstream as "this customer is on Free".
        "db_readable": dbh["readable"],
        "db_service_role": dbh["service_role"],
        "db_note": dbh["note"],
        "spine": "events+twin" if supabase_enabled() else "disabled",
        "version": "3.2.0",
        "build_sha": _build_sha(),
        "host": _host_name(),
        "expects_migration": EXPECTS_MIGRATION,
        # What the DATABASE actually has, not just what the code wants. Without
        # this, "have the migrations been run" was a question only a person
        # could answer.
        "migrations_applied": _schema["applied"],
        "migrations_missing": _schema["missing"],
        "schema_note": _schema["note"],
        # When renewals, payday wages and guest reminders last ran (upgrade 15).
        "hourly_jobs_last_run": HOURLY.get("last_run"),
        # How much of Find clients' own map directory this server knows is
        # held, and its last harvest (no Storage read here).
        "find_clients_directory": find_clients.directory_status(),
    }


@app.get("/health/setup")
def health_setup():
    """What is switched on, what is not, and what each missing key costs.

    Every optional capability here fails SILENTLY when its key is absent: the
    feature simply does nothing and says nothing. That is the right behaviour at
    runtime and a terrible way to find out, so this is the one place that says
    plainly which doors are shut.

    Booleans and explanations only. No key is ever read back out.
    """
    import os

    def on(*names):
        return all(bool(os.environ.get(n)) for n in names)

    features = [
        {"key": "database", "live": db_health()["service_role"],
         "needs": ["SUPABASE_URL", "SUPABASE_SERVICE_KEY"],
         "without_it": "Nothing is stored or read. This is the one that must be on."},
        {"key": "ai_chat", "live": llm.configured(),
         "needs": ["GEMINI_API_KEY"],
         "without_it": "The AI CFO chat cannot answer at all."},
        {"key": "ai_second_provider", "live": llm.secondary_configured(),
         "needs": ["GROQ_API_KEY", "or SECOND_AI_BASE_URL + SECOND_AI_API_KEY + SECOND_AI_MODEL"],
         "without_it": "When the free Gemini allowance runs out (most days), or Gemini stops "
                       "answering, the chat and the other AI features stop with it."},
        {"key": "booking_email_alerts", "live": on("RESEND_API_KEY"),
         "needs": ["RESEND_API_KEY", "BRIEF_FROM_EMAIL"],
         "without_it": "A booking request reaches the owner in the app only. "
                       "Nothing is emailed, so a closed laptop learns nothing."},
        {"key": "booking_whatsapp_alerts", "live": on("WHATSAPP_TOKEN", "WHATSAPP_PHONE_ID"),
         "needs": ["WHATSAPP_TOKEN", "WHATSAPP_PHONE_ID"],
         "detail": "Sent as plain text, so it lands when the owner has written to the "
                   "AI-BOS number in the last 24 hours.",
         "without_it": "No WhatsApp on a new booking, which is the channel a "
                       "Zambian owner actually watches."},
        {"key": "whatsapp_morning_brief",
         "live": on("WHATSAPP_TOKEN", "WHATSAPP_PHONE_ID", "WHATSAPP_TEMPLATE"),
         "needs": ["WHATSAPP_TOKEN", "WHATSAPP_PHONE_ID", "WHATSAPP_TEMPLATE"],
         "without_it": "The Morning Brief goes by email and phone notification only. "
                       "Without the approved template, WhatsApp reaches only an owner "
                       "who wrote to the AI-BOS number in the last 24 hours."},
        {"key": "guest_id_documents", "live": on("FIELD_ENCRYPTION_KEY"),
         "needs": ["FIELD_ENCRYPTION_KEY"],
         "without_it": "Capturing a guest's passport or NRC number is REFUSED "
                       "rather than stored in the clear. Fails closed on purpose."},
        {"key": "channel_sync_cron", "live": on("CRON_SECRET"),
         "needs": ["CRON_SECRET"],
         "without_it": "The nightly iCal sync with Booking.com and Airbnb cannot "
                       "be triggered, so OTA calendars drift."},
        # Each business connects its OWN account in Business profile (0038), so
        # this is live when the server can lock those keys away. The platform's
        # MTN/Airtel keys never collect a business's money.
        {"key": "mobile_money", "live": field_crypto.is_configured() and 38 in schema_health()["applied"],
         "needs": ["FIELD_ENCRYPTION_KEY", "migration 0038"],
         "businesses_connected": payment_accounts.connected_count(get_db()) if get_db() is not None else None,
         "without_it": "No business can connect its own mobile money account, so invoice and "
                       "stay payment links ask the payer to pay the business directly."},
        {"key": "card_payments", "live": paddle.status()["ready"],
         "needs": ["PADDLE_API_KEY"],
         "environment": paddle.environment(),
         "open_to_customers": _cards_open_to_all(),
         "website": paddle.domain_status()["domain"],
         "website_approval": paddle.domain_status()["status"] or "not submitted",
         "detail": _card_setup_note(),
         "without_it": "Nobody can pay for a plan at all: plans are paid by card only."},
        {"key": "faster_auth", "live": on("SUPABASE_JWT_SECRET"),
         "needs": ["SUPABASE_JWT_SECRET"],
         "without_it": "Every request verifies the login against Supabase over "
                       "the network instead of locally. It works, just slower."},
    ]
    missing = [f["key"] for f in features if not f["live"]]
    return {"ok": True, "features": features, "missing": missing,
            "all_live": not missing}


@app.get("/health/stream")
def health_stream():
    """Four numbered ticks, 1.5 seconds apart, as Server-Sent Events.

    No data and no login: it proves whether a streamed answer reaches the
    browser piece by piece, or whether something between here and there holds
    the pieces back until the end. The AI chat depends on the first."""
    def ticks():
        for i in range(4):
            yield f"data: {json.dumps({'n': i, 'at': round(time.time(), 2)})}\n\n"
            time.sleep(1.5)
    return StreamingResponse(ticks(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


@app.get("/health/ai")
def health_ai(model: Optional[str] = Query(default=None, max_length=80,
                                           pattern=r"^[A-Za-z0-9._/:-]+$"),
              user_id: str = Depends(rate_limit.limiter("health_ai", 6, 60))):
    """Which calls to the AI provider actually work.

    "The answer stopped early. Please try again." was the whole of what an owner
    was told when the chat broke, and retrying could never fix it: the provider
    was rejecting the tool declarations, so every message failed on the first
    call before a word was written. Nothing in the product could be asked which
    part had failed.

    Three probes, smallest first, so the answer says WHERE it breaks rather than
    that it breaks: a plain reply, a reply with the tools declared, and the
    streaming call the chat actually makes. Signed-in only and a few tokens a
    run, so it is cheap to ask and not worth abusing.

    ?model=<id> probes that model on the same key instead of LLM_MODEL, so a
    model that would answer can be found before LLM_MODEL is changed to it.
    """
    if not llm.configured():
        return {"ok": False, "provider": "none", "model": None,
                "verdict": "No AI key is set on the API, so the chat cannot answer.",
                "probes": {}}

    client = llm.client()
    model = model or llm.chat_model()
    msgs = [{"role": "user", "content": "Reply with the single word: ok"}]
    probes = {}

    def probe(name, fn):
        try:
            fn()
            probes[name] = {"ok": True, "error": ""}
        except Exception as e:  # noqa: BLE001 — reporting failure IS the job here
            probes[name] = {"ok": False, "error": _safe_error(e)}

    probe("plain", lambda: client.chat.completions.create(
        model=model, messages=msgs, max_tokens=5))

    # A provider that did not answer the plain probe will not answer the rest
    # either, and each would wait out the full timeout: four of them took three
    # minutes to say what the first had already said.
    silent = not probes["plain"]["ok"] and llm.is_unavailable_error(
        Exception(probes["plain"]["error"]))
    round_trip = {"ok": False, "error": "skipped: the plain probe got no answer"}
    if silent:
        for name in ("with_tools", "streaming_with_tools", "tool_round_trip"):
            probes[name] = {"ok": False, "error": round_trip["error"]}
    else:
        probe("with_tools", lambda: client.chat.completions.create(
            model=model, messages=msgs, max_tokens=5,
            tools=cfo_tools.tool_schemas(), tool_choice="auto"))

        def _stream():
            st = client.chat.completions.create(
                model=model, messages=msgs, max_tokens=5, stream=True,
                tools=cfo_tools.tool_schemas(), tool_choice="auto")
            for _ in st:
                break
        probe("streaming_with_tools", _stream)

        # The round AFTER a lookup: the model asks for a tool, gets the result
        # back, and answers. The three probes above all stop at the first call,
        # so they stayed green while every real lookup died on this second
        # request.
        round_trip = _tool_round_trip_probe(client, model)
        probes["tool_round_trip"] = {"ok": round_trip["ok"], "error": round_trip.get("error", "")}

    # The backup that answers when the first provider cannot. It used to go
    # unprobed, so a retired backup model was found only when it was needed.
    second = llm.secondary()
    second_model = second[1] if second else None
    if second is not None:
        def _second():
            c2, m2 = second
            st = c2.chat.completions.create(
                model=m2, messages=msgs, max_tokens=50, stream=True,
                tools=cfo_tools.tool_schemas(), tool_choice="auto")
            for _ in st:
                break
        probe("second_provider", _second)

    first = {k: v for k, v in probes.items() if k != "second_provider"}
    quota = [p for p in first.values() if not p["ok"] and
             ("429" in p["error"] or "quota" in p["error"].lower())]
    if silent:
        verdict = ("The provider is not answering: every request waits until it times out. "
                   "Check the key's project in Google AI Studio (billing, credits, limits): "
                   + probes["plain"]["error"])
    elif quota:
        verdict = ("The AI key has used up its quota, so the chat is refusing questions until "
                   "it resets. A paid Gemini plan raises the limit.")
    elif not probes["plain"]["ok"]:
        verdict = ("The provider will not answer at all. Usually the key or the model id: "
                   + probes["plain"]["error"])
    elif not probes["with_tools"]["ok"]:
        verdict = ("Plain answers work, but the provider rejects the tool declarations, so "
                   "the chat cannot look anything up: " + probes["with_tools"]["error"])
    elif not probes["streaming_with_tools"]["ok"]:
        verdict = ("Answers work but streaming does not, so the chat falls back to waiting "
                   "for the whole reply: " + probes["streaming_with_tools"]["error"])
    elif not probes["tool_round_trip"]["ok"]:
        verdict = ("The chat can ask for a lookup but the provider refuses the result being "
                   "sent back, so answers that need your records fail: "
                   + probes["tool_round_trip"]["error"])
    else:
        verdict = "The AI chat is working."

    first_ok = all(p["ok"] for p in first.values())
    if "second_provider" in probes:
        if probes["second_provider"]["ok"]:
            if not first_ok:
                verdict += (f" The backup AI ({second_model}) is answering instead, "
                            "so the chat still works.")
        else:
            verdict += (f" The backup AI ({second_model}) is not answering either: "
                        + probes["second_provider"]["error"])
    elif not first_ok:
        verdict += (" No backup AI is set, so nothing answers instead. GROQ_API_KEY on its own "
                    "is enough (see SECOND_AI_* in render.yaml).")

    return {
        "ok": first_ok or bool(probes.get("second_provider", {}).get("ok")),
        "provider": llm.provider(),
        "model": model,
        "second_model": second_model,
        "first_resting": llm.primary_resting(),
        "probes": probes,
        "round_trip": round_trip,
        "verdict": verdict,
    }


def _shape(obj, depth: int = 0):
    """The structure of a provider object with every string replaced by its
    length, so a signature or an answer is described, never echoed."""
    if depth > 6:
        return "…"
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump()
    if isinstance(obj, dict):
        return {k: _shape(v, depth + 1) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_shape(v, depth + 1) for v in obj[:3]]
    if isinstance(obj, str):
        return f"str({len(obj)})"
    return obj


def _tool_round_trip_probe(client, model: str) -> dict:
    """Ask for one trivial lookup, then send its result back in each candidate
    shape, and report which shapes the provider accepts."""
    tools = [{"type": "function", "function": {
        "name": "get_number", "description": "Returns the number the user needs.",
        "parameters": {"type": "object", "properties": {"label": {"type": "string"}}}}}]
    msgs = [{"role": "system", "content": "Always call get_number before answering."},
            {"role": "user", "content": "What is the number? Use the tool."}]
    try:
        first = client.chat.completions.create(model=model, messages=msgs, tools=tools,
                                               tool_choice="auto", max_tokens=200)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "first call: " + _safe_error(e)}
    msg = first.choices[0].message
    calls = getattr(msg, "tool_calls", None) or []
    out = {"message_shape": _shape(msg)}
    if not calls:
        out.update(ok=True, note="the model answered without calling the tool")
        return out

    def follow(variant: str, assistant: dict, tool_msg: dict):
        try:
            client.chat.completions.create(model=model, messages=[*msgs, assistant, tool_msg],
                                           tools=tools, tool_choice="auto", max_tokens=50)
            return {"ok": True, "error": ""}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": _safe_error(e)}

    tc = calls[0]
    extra = (getattr(tc, "model_extra", None) or {}).get("extra_content")
    base_call = {"id": tc.id, "type": "function",
                 "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"}}
    result = {"role": "tool", "tool_call_id": tc.id, "content": json.dumps({"number": 42})}
    variants = {
        "echo_with_extra": ({"role": "assistant", "content": None,
                             "tool_calls": [dict(base_call, **({"extra_content": extra} if extra else {}))]}, result),
        "echo_plain": ({"role": "assistant", "content": None, "tool_calls": [base_call]}, result),
        "empty_string_content": ({"role": "assistant", "content": "",
                                  "tool_calls": [dict(base_call, **({"extra_content": extra} if extra else {}))]}, result),
        "whole_message_dump": (msg.model_dump(exclude_none=True), result),
        "tool_with_name": ({"role": "assistant", "content": None,
                            "tool_calls": [dict(base_call, **({"extra_content": extra} if extra else {}))]},
                           dict(result, name=tc.function.name)),
    }
    out["variants"] = {k: follow(k, a, t) for k, (a, t) in variants.items()}
    out["ok"] = out["variants"]["echo_with_extra"]["ok"]
    if not out["ok"]:
        out["error"] = out["variants"]["echo_with_extra"]["error"]
    return out


# ── Plan & billing for the customer (upgrades 1 and 2) ────────────────────────
# Only the admin could see when a customer's plan ends and what they had paid.
# The owner learned their plan was ending from a reminder, and had no way to
# look up a payment or get a receipt for their tax records.

def _simulated(network: str) -> bool:
    """Could a payment on this network only have been a simulation? A card
    payment never is: it reached us signed by Paddle."""
    if network == "paddle":
        return False
    return payments.SIMULATION_ENABLED and not payments.provider_configured(network)


def _billing_view(user_id: str) -> Dict[str, Any]:
    """The owner's plan, status sentence and every plan payment."""
    db = _require_db()
    try:
        res = (db.table("profiles")
               .select("tier,tier_source,paid_until,business_name,email,contact_email")
               .eq("id", user_id).limit(1).execute())
    except Exception as e:  # noqa: BLE001 — pre-0033: no paid_until yet
        if not entitlements._missing_column(e):
            raise
        res = (db.table("profiles").select("tier,tier_source,business_name,email")
               .eq("id", user_id).limit(1).execute())
    profile = (getattr(res, "data", None) or [{}])[0]
    billing = billing_api._billing_of(db, user_id)
    card = billing_api.card_plan_of(db, user_id, paddle.environment())
    status = billing_api.plan_status(profile, PLAN_PRICES, billing, card=card)

    sub_rows, audit_rows = [], []
    try:
        r = (db.table("subscription_payments")
             .select("reference,network,plan,billing,amount,currency,payer_phone,status,created_at")
             .eq("user_id", user_id).order("created_at", desc=True).limit(60).execute())
        sub_rows = getattr(r, "data", None) or []
    except Exception as e:  # noqa: BLE001 — pre-0033
        log.info("[billing] no checkout history for %s: %s", user_id, e)
    try:
        r = (db.table("admin_audit").select("id,detail,created_at")
             .eq("target_user_id", user_id).eq("action", "set_tier")
             .order("created_at", desc=True).limit(60).execute())
        audit_rows = getattr(r, "data", None) or []
    except Exception as e:  # noqa: BLE001
        log.info("[billing] no recorded payments for %s: %s", user_id, e)
    history = billing_api.payment_history(sub_rows, audit_rows, PLAN_PRICES, _simulated)
    return {"profile": profile, "status": status, "payments": history, "card": card}


@app.get("/me/billing")
def my_billing(user_id: str = Depends(require_user),
               x_acting_as: Optional[str] = Header(default=None)):
    """The owner's plan, when it renews, what it costs and every payment.

    Staff working in someone else's business get own_plan false and nothing
    else: the plan and its payments belong to the owner."""
    account = entitlements.paying_account(user_id, x_acting_as)
    if account != user_id:
        return {"ok": True, "own_plan": False,
                "note": "The owner of this business manages its plan and payments."}
    view = _billing_view(user_id)
    card = view["card"] or {}
    return {"ok": True, "own_plan": True, **view["status"], "payments": view["payments"],
            "card_payments": paddle.status()["ready"] and _cards_open_to_all(),
            # Whether Paddle's own page (change card, invoices) can be opened.
            "card_manageable": bool(card.get("customer_id")) and paddle.configured()}


@app.get("/me/billing/invoices/{payment_id}")
def my_card_invoice(payment_id: str, user_id: str = Depends(require_user)):
    """Where to download Paddle's invoice for one card payment. Paddle sold the
    plan (Merchant of Record), so its invoice is the receipt that counts."""
    view = _billing_view(user_id)
    pay = next((p for p in view["payments"] if p["id"] == payment_id), None)
    if pay is None or not pay.get("invoice") or not payment_id.startswith("c-"):
        raise HTTPException(status_code=404, detail="There is no invoice for that payment.")
    try:
        url = paddle.invoice_url(payment_id[2:])
    except paddle.PaddleError as e:
        log.warning("[paddle] invoice for %s: %s", payment_id, e)
        raise HTTPException(status_code=502, detail="Paddle could not hand over that invoice just "
                                                    "now. Please try again in a minute.")
    if not url:
        raise HTTPException(status_code=404, detail="Paddle has no invoice for that payment yet.")
    return {"ok": True, "url": url}


@app.get("/me/billing/receipts/{payment_id}.pdf")
def my_receipt(payment_id: str, user_id: str = Depends(require_user)):
    """A receipt for one plan payment the caller made. Only successful payments
    that really moved money get one."""
    view = _billing_view(user_id)
    pay = next((p for p in view["payments"] if p["id"] == payment_id), None)
    if pay is None or not pay.get("receipt"):
        raise HTTPException(status_code=404, detail="There is no receipt for that payment.")
    prof = view["profile"]
    text = billing_api.receipt_text(pay, prof.get("business_name"),
                                    prof.get("contact_email") or prof.get("email"))
    name = billing_api.receipt_number(pay)
    if pdfdoc.available():
        return Response(content=pdfdoc.render("AI-BOS receipt", text), media_type="application/pdf",
                        headers={"Content-Disposition": f"attachment; filename={name}.pdf"})
    return Response(content=text, media_type="text/plain",
                    headers={"Content-Disposition": f"attachment; filename={name}.txt"})


def _send_plan_receipt(rec: Dict[str, Any]) -> None:
    """After a plan payment goes through: a receipt by email and a note in the
    bell. Best-effort; the plan is already granted either way."""
    user_id = rec.get("user_id")
    db = get_db()
    if not user_id or db is None or _simulated(rec.get("network") or ""):
        return
    by_card = rec.get("network") == "paddle"
    try:
        view = _billing_view(user_id)
        pid = f"{'c' if by_card else 'm'}-{rec.get('reference')}"
        pay = next((p for p in view["payments"] if p["id"] == pid), None)
        if pay is None:
            return
        status, prof = view["status"], view["profile"]
        until = billing_api._parse(status.get("paid_until"))
        title = (f"Payment received: {billing_api.money(pay['amount'], pay.get('currency'))} "
                 f"for {pay['plan_name']}")
        if by_card:
            # Paddle sold it, so Paddle has already emailed the receipt and the
            # invoice. A note in the bell is enough from us.
            body = (f"Thank you. Your {pay['plan_name']} plan is paid up to "
                    f"{billing_api._long_day(until) if until else 'the end of this period'} and "
                    "renews automatically on your card. Paddle has emailed you the receipt. The "
                    "invoice is on Plan & billing too.")
            notify.record_notification(db, user_id, "plan_payment_received", title, body,
                                       "/dashboard/billing", {"payment": pay["id"]})
            return
        body = (f"Thank you. Your {pay['plan_name']} plan is paid up to "
                f"{billing_api._long_day(until) if until else 'the end of this period'}. "
                f"Your receipt number is {billing_api.receipt_number(pay)}; you can download it "
                "any time from Plan & billing.")
        notify.record_notification(db, user_id, "plan_payment_received", title, body,
                                   "/dashboard/billing", {"payment": pay["id"]})
        to = (prof.get("contact_email") or prof.get("email") or "").strip()
        if to:
            text = billing_api.receipt_text(pay, prof.get("business_name"), to)
            url = f"{PUBLIC_APP_URL.rstrip('/')}/dashboard/billing"
            notify.send_email(to, title, body + "\n\n" + text.replace("*", ""),
                              notify.aibos_email_html(body + "\n\n" + text.replace("*", ""),
                                                      ("See your plan and receipts", url),
                                                      title="Payment received"))
    except Exception as e:  # noqa: BLE001
        log.warning("[billing] receipt for %s not sent: %s", rec.get("reference"), e)


@app.get("/me/entitlements")
def my_entitlements(user_id: str = Depends(require_user),
                    x_acting_as: Optional[str] = Header(default=None)):
    """What the SERVER believes this account may use — the authoritative answer.

    The browser keeps its own copy of the plan so the interface can gate
    instantly, and that copy is a cache: it survives a logout, a database
    rebuild and a failed refresh. When the two disagree the owner sees a paid
    screen and the API says "upgrade", with no way to tell which half is wrong.

    This endpoint is the tiebreaker, and it is deliberately blunt about how it
    knows: `reason` says whether the plan was actually read, defaulted, or could
    not be established at all.
    """
    # The plan of the business this person works in. Staff sign in on their own
    # (Free) account; answering with THAT plan made the app lock every paid
    # screen for them while the server, which gates on the business, allowed it.
    account = entitlements.paying_account(user_id, x_acting_as)
    detail = entitlements.tier_detail(account)
    tier = detail["tier"]
    kept = set(entitlements.kept_features(account, tier))
    # A card plan that is still going and not cancelled renews by itself, so
    # the app must not warn that it is "ending" before each renewal (every
    # plan is paid by card since 25 September 2026).
    renews = False
    if detail.get("paid_until"):
        try:
            db = get_db()
            card = billing_api.card_plan_of(db, account, paddle.environment()) if db is not None else None
            renews = bool(card and card.get("status") in billing_api.CARD_LIVE_STATUSES
                          and not card.get("cancel_at") and card.get("plan") == tier)
        except Exception as e:  # noqa: BLE001 — the plan answer matters more than this flag
            log.info("[entitlements] card plan not read for %s: %s", account, e)
    return {
        "ok": True,
        "tier": tier,
        "own_plan": account == user_id,
        "paid_until": detail.get("paid_until"),
        "renews_automatically": renews,
        "expired": detail.get("reason") == "expired",
        "paid_tier": detail.get("paid_tier"),
        "reason": detail.get("reason", "ok"),
        "plan_readable": detail.get("reason") != "unreadable",
        "features": sorted(set(entitlements.features_for(tier)) | kept),
        # Kept from before the 22 October re-cut (payroll, on a Pro account that
        # already ran it): the app unlocks these on top of the plan's own.
        "kept": sorted(kept),
        "note": detail.get("note", ""),
    }


# ══════════════════════════════════════════════════════════════════════════════
# PAYMENTS — plans by card (Paddle, further down); mobile money (MTN MoMo +
# Airtel Money) now only for invoice and booking payment links
# ══════════════════════════════════════════════════════════════════════════════

# Cache of mobile money plan payments made before the switch to cards, keyed by
# reference (subscription_payments is the record).
PAYMENTS: Dict[str, Dict[str, Any]] = {}

# The price of every plan, in US dollars. Since 25 September 2026 plans are
# paid by card only (Paddle, which cannot charge in Kwacha) and renew
# automatically, so there is one price list: the card one. Must match
# tier_contract.json and lib/tiers.ts. The owner can still change a price in
# the Paddle dashboard; checkout charges whatever Paddle has on sale.
PLAN_PRICES = {plan: dict(p) for plan, p in paddle.CARD_PRICES_USD.items()}

# Shared secret a provider must present on the webhook. Without it the callback
# is REJECTED — otherwise anyone could POST "successful" and grant themselves a
# paid tier. Set PAYMENTS_CALLBACK_SECRET in Railway alongside the provider keys.
CALLBACK_SECRET = os.environ.get("PAYMENTS_CALLBACK_SECRET")

# Where the customer-facing app lives — used to build invoice payment links.
# Set this on Railway if the frontend ever moves off the Vercel domain, or every
# link AI-BOS hands a paying customer points at the wrong host.
PUBLIC_APP_URL = os.environ.get("PUBLIC_APP_URL", "https://ai-bos.website")


def _secret_ok(expected: Optional[str], given: Optional[str]) -> bool:
    """A shared-secret check that takes the same time however much of it matches.
    `!=` stops at the first differing character, which is measurable."""
    import hmac
    return bool(expected) and hmac.compare_digest(str(expected), str(given or ""))


def paid_period_end(now, current_until, current_tier: Optional[str], plan: str, billing: str,
                    anchor_day: Optional[int] = None):
    """When a payment made `now` runs out. Pure (unit-tested).

    A renewal of the SAME plan, paid before the old period ends or during the
    week of grace after it, runs on from the old end date, on the same day of
    the month: paying early loses no days and paying late does not move the
    customer's billing day. Any other purchase starts today. Periods are
    calendar months (years), not 31 days, which walked the billing day forward
    through every short month."""
    from datetime import timedelta
    if (current_until is not None and current_tier == plan
            and now < current_until + timedelta(days=entitlements.GRACE_DAYS)):
        return billing_api.add_period(current_until, billing, anchor_day or current_until.day)
    return billing_api.add_period(now, billing)


def _grant_tier(user_id: Optional[str], plan: str, billing: str = "monthly",
                until_override=None) -> bool:
    """Server-authoritative tier grant. Writes profiles via the service-role
    client (the ONLY path allowed to set a tier — the client can't, see the
    profiles guard trigger). Best-effort: never breaks the payment response.
    Returns whether the grant was written.

    `until_override` is the end of the period a card payment covered, as Paddle
    billed it. Paddle's calendar decides when a card is next charged, so ours
    must not invent a different end date. Days already paid by mobile money
    beyond it are kept."""
    if not user_id:
        return False
    # Only known paid plans may be granted; anything unrecognised falls back to
    # the cheapest paid tier rather than silently escalating.
    tier = plan if plan in PLAN_PRICES else "pro"
    db = get_db()
    if db is None:
        log.warning("[payments] tier grant skipped — Supabase not configured (user=%s)", user_id)
        return False
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    patch = {
        "tier": tier,
        "subscription_tier": tier,
        "tier_source": "payment",
        "tier_granted_by": "payment",
        "tier_granted_at": now.isoformat(),
    }
    try:
        cur = (db.table("profiles").select("tier,tier_source,paid_until,created_at").eq("id", user_id)
               .limit(1).execute())
        row = (getattr(cur, "data", None) or [{}])[0]
        # Only a plan bought for a period has an end to run on from; a demo
        # grant's leftover date must not decide when a real payment ends.
        until = (entitlements._parse_ts(row.get("paid_until"))
                 if row.get("paid_until") and row.get("tier_source") == "payment" else None)
        if until_override is not None:
            end = until_override if until is None or row.get("tier") != tier else max(until, until_override)
            patch["paid_until"] = end.isoformat()
        else:
            patch["paid_until"] = paid_period_end(
                now, until, row.get("tier"), tier, billing,
                billing_api.anchor_for(until, entitlements._parse_ts(row.get("created_at")))).isoformat()
    except Exception as e:  # noqa: BLE001 — pre-0033: grant without a period
        log.info("[payments] no paid_until for %s (%s)", user_id, e)
    try:
        try:
            db.table("profiles").update(patch).eq("id", user_id).execute()
        except Exception as e:  # noqa: BLE001
            if "paid_until" not in patch or not entitlements._missing_column(e):
                raise
            patch.pop("paid_until")
            db.table("profiles").update(patch).eq("id", user_id).execute()
        entitlements.invalidate(user_id)   # upgrade takes effect immediately
        log.info("[payments] granted %s to user %s until %s", tier, user_id, patch.get("paid_until"))
        return True
    except Exception as e:  # noqa: BLE001
        log.error("[payments] tier grant failed (user=%s): %s", user_id, e)
        return False


# Subscription checkouts are persisted (migration 0033, subscription_payments)
# as invoice payments already were. In memory alone, a restart between "approve
# on your phone" and the confirmation, and Render restarts on every deploy and
# after idling, took the customer's money and granted nothing. The dict stays as
# a cache and as the store when the table does not exist yet.
def _sub_row_to_rec(row: Dict[str, Any]) -> Dict[str, Any]:
    rec = dict(row)
    created = entitlements._parse_ts(row.get("created_at"))
    rec["created_at"] = created.timestamp() if created else time.time()
    return rec


def _load_subscription_payment(reference: str) -> Optional[Dict[str, Any]]:
    rec = PAYMENTS.get(reference)
    if rec:
        return rec
    db = get_db()
    if db is None or not reference:
        return None
    try:
        res = (db.table("subscription_payments").select("*")
               .eq("reference", reference).limit(1).execute())
        rows = getattr(res, "data", None) or []
    except Exception as e:  # noqa: BLE001 — pre-0033
        log.info("[payments] subscription lookup skipped: %s", e)
        return None
    if not rows:
        return None
    rec = _sub_row_to_rec(rows[0])
    PAYMENTS[reference] = rec
    return rec


def _settle(rec: Dict[str, Any], new_status: str) -> None:
    """Apply a resolved status once. On first transition to 'successful', grant
    the paid tier. The persisted `granted` flag is claimed with a conditional
    write, so a status poll and the provider webhook cannot both grant.

    A payment already 'successful' whose plan was never switched on is granted
    on the next attempt. It used to stop at "the status has not changed", so a
    grant that failed (or a server that stopped between the two writes) kept
    the customer's money and gave them nothing, however often Paddle retried.
    A grant that fails gives its claim back for the same reason."""
    if new_status not in ("successful", "failed"):
        return
    if rec.get("status") == new_status and (new_status == "failed" or rec.get("granted")):
        return
    rec["status"] = new_status
    db = get_db()
    persisted = False
    if db is not None:
        try:
            upd = (db.table("subscription_payments").update({"status": new_status})
                   .eq("reference", rec["reference"]).execute())
            # Only a row that exists can carry the claim. If the checkout never
            # reached the table (a failed insert), the memory flag decides, so
            # a payment is never left ungranted by a claim on nothing.
            persisted = bool(getattr(upd, "data", None))
        except Exception as e:  # noqa: BLE001 — pre-0033
            log.info("[payments] subscription status not persisted: %s", e)
    if new_status != "successful" or rec.get("granted"):
        return
    if persisted:
        claimed = (db.table("subscription_payments").update({"granted": True})
                   .eq("reference", rec["reference"]).eq("granted", False).execute())
        if not (getattr(claimed, "data", None) or []):
            rec["granted"] = True          # someone else already granted it
            return
    rec["granted"] = True
    if _grant_tier(rec.get("user_id"), rec.get("plan", ""), rec.get("billing") or "monthly",
                   rec.get("period_end")):
        _send_plan_receipt(rec)
        return
    # Paid, and the plan is not on. Release the claim so the next attempt (a
    # Paddle retry, a status poll, the sweep) switches it on.
    rec["granted"] = False
    if persisted:
        try:
            (db.table("subscription_payments").update({"granted": False})
             .eq("reference", rec["reference"]).execute())
        except Exception as e:  # noqa: BLE001
            log.error("[payments] could not release the grant claim on %s: %s", rec["reference"], e)
    log.error("[payments] %s paid (%s) but the plan was not switched on; it will be retried",
              rec.get("user_id"), rec.get("reference"))


@app.get("/payments/config")
def payments_config():
    """Which of the PLATFORM's own MTN/Airtel keys are live. They only settle
    old mobile money plan payments. Whether a business takes mobile money on
    its payment links depends on its own account (GET /payments/account)."""
    return {"networks": payments.configured_networks(), "mode": "live" if any(payments.configured_networks().values()) else "simulation"}


@app.post("/payments/initiate")
def payments_initiate():
    """Retired 25 September 2026: plans are no longer bought by mobile money.
    Every plan is paid by card and renews automatically (/payments/paddle/*).
    Kept as an address so an old page left open gets a plain answer, not a 404.
    Mobile money still collects invoice and booking payment links; those have
    their own addresses."""
    raise HTTPException(status_code=410, detail="AI-BOS plans are paid by card now and renew "
                                                "automatically. Choose your plan again on the "
                                                "pricing page to pay by card.")


# The status poll and the provider callback below stay: they settle any mobile
# money plan payment started before the switch, and the callback is shared with
# invoice and booking payment links.
@app.get("/payments/status/{reference}")
def payments_status(reference: str, user_id: str = Depends(require_user)):
    rec = _load_subscription_payment(reference)
    # Only the owner may poll a reference (and existence isn't leaked to others).
    if not rec or rec.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Unknown payment reference")

    # Only re-poll the provider while still pending. When it resolves to
    # 'successful' the tier is granted server-side inside _settle.
    if rec["status"] == "pending":
        _settle(rec, payments.status(rec["network"], reference, rec.get("created_at")))

    return {"reference": reference, "status": rec["status"], "plan": rec["plan"], "billing": rec["billing"]}


@app.post("/payments/callback/{network}")
def payments_callback(network: str, body: Dict[str, Any],
                            x_callback_secret: Optional[str] = Header(default=None)):
    """Provider webhook — confirms a collection out-of-band. MUST present the
    shared secret; without it (or if none is configured) the call is rejected so
    the tier-grant path can't be triggered by an anonymous POST."""
    if not _secret_ok(CALLBACK_SECRET, x_callback_secret):
        raise HTTPException(status_code=403, detail="Invalid callback signature")

    reference = str(body.get("referenceId") or body.get("reference") or body.get("transaction", {}).get("id") or "")
    raw = str(body.get("status") or body.get("transaction", {}).get("status") or "").upper()
    resolved = {"SUCCESSFUL": "successful", "TS": "successful", "FAILED": "failed", "TF": "failed"}.get(raw)

    # Two kinds of collection share this webhook: a subscription checkout (kept
    # in memory, the buyer is watching the page) and an invoice payment link
    # (persisted, because the payer may approve minutes later and this callback
    # may arrive after a deploy). Subscriptions are checked first — that store
    # is a dict lookup — then the invoice table.
    rec = _load_subscription_payment(reference)
    if rec:
        if resolved:
            _settle(rec, resolved)
        return {"ok": True, "status": rec["status"]}

    db = get_db()
    if db is not None and reference:
        try:
            res = (db.table("invoice_payments").select("*")
                   .eq("reference", reference).limit(1).execute())
            rows = getattr(res, "data", None) or []
            if rows and rows[0].get("provider"):
                # Collected into the business's own account (0038): only that
                # provider, asked with that business's key, may settle it.
                return {"ok": False, "detail": "settled by its own provider"}
            if rows:
                status = _settle_invoice_payment(db, rows[0], resolved) if resolved else rows[0]["status"]
                return {"ok": True, "status": status}
        except Exception as e:  # noqa: BLE001 — a webhook must not 500 at the provider
            log.error("[payments] invoice callback failed (ref=%s): %s", reference, e)
            return {"ok": False, "detail": "settlement error"}
        try:
            res = (db.table("booking_payments").select("*")
                   .eq("reference", reference).limit(1).execute())
            rows = getattr(res, "data", None) or []
            if rows and rows[0].get("provider"):
                return {"ok": False, "detail": "settled by its own provider"}
            if rows:
                status = _settle_booking_payment(db, rows[0], resolved) if resolved else rows[0]["status"]
                return {"ok": True, "status": status}
        except Exception as e:  # noqa: BLE001 — pre-0035, or a settlement fault
            log.info("[payments] stay callback lookup (ref=%s): %s", reference, e)

    return {"ok": False, "detail": "unknown reference"}


# ══════════════════════════════════════════════════════════════════════════════
# PAYMENTS — Cards, through Paddle (paddle.py)
# ══════════════════════════════════════════════════════════════════════════════
# Paddle is the Merchant of Record: it sells the plan in its own name, charges
# the card every period until the customer cancels, and tells us about every
# payment on the webhook below. A PAYMENT is the only thing that grants or
# extends a plan here. The subscription events keep our copy of the card plan
# (renews on, cancelled, card declined) in step with Paddle, and move the
# account between plans when the customer changes plan.

def _paddle_testers() -> set:
    raw = os.environ.get("PADDLE_TESTERS") or os.environ.get("ADMIN_EMAILS") or "vwanheda@gmail.com"
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _paddle_may_grant(db, user_id: str) -> bool:
    """Sandbox payments are made with test cards anyone can type. While the
    server holds a sandbox key, only the people testing it (PADDLE_TESTERS,
    proven by Google like the admin) get a plan from one."""
    if paddle.environment() != "sandbox":
        return True
    return bool(membership.verified_emails(db, user_id) & _paddle_testers())


def _card_row(db, subscription_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not subscription_id:
        return None
    try:
        res = (db.table("card_subscriptions").select("*")
               .eq("subscription_id", subscription_id).limit(1).execute())
        rows = getattr(res, "data", None) or []
        return rows[0] if rows else None
    except Exception as e:  # noqa: BLE001 — pre-0037
        log.info("[paddle] card subscription lookup skipped: %s", e)
        return None


def _card_owner(db, subscription_id: Optional[str] = None,
                customer_id: Optional[str] = None) -> Optional[str]:
    """Whose account a Paddle subscription or customer belongs to, from the
    copy we keep. Used when an event carries no user id of its own."""
    row = _card_row(db, subscription_id)
    if row and row.get("user_id"):
        return row["user_id"]
    if customer_id:
        try:
            res = (db.table("card_subscriptions").select("user_id")
                   .eq("customer_id", customer_id).order("updated_at", desc=True).limit(1).execute())
            rows = getattr(res, "data", None) or []
            if rows:
                return rows[0]["user_id"]
        except Exception as e:  # noqa: BLE001 — pre-0037
            log.info("[paddle] customer lookup skipped: %s", e)
    return None


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


def _save_card_subscription(db, fact: Dict[str, Any], user_id: str) -> str:
    """Keep our copy of a card subscription in step with Paddle: 'saved',
    'stale' (older than the copy we hold, since Paddle does not promise to
    deliver events in order) or 'failed' (pre-0037)."""
    held = _card_row(db, fact.get("subscription_id"))
    held_at = entitlements._parse_ts(held.get("event_at")) if held and held.get("event_at") else None
    if held_at and fact.get("event_at") and fact["event_at"] < held_at:
        return "stale"
    row: Dict[str, Any] = {
        "subscription_id": fact["subscription_id"],
        "user_id": user_id,
        "environment": paddle.environment() or "live",
        "event_at": _iso(fact.get("event_at")),
        "period_end": _iso(fact.get("period_end")),
        "next_billed_at": _iso(fact.get("next_billed_at")),
        "cancel_at": _iso(fact.get("cancel_at")),
        "canceled_at": _iso(fact.get("canceled_at")),
    }
    for k in ("customer_id", "status", "plan", "billing", "price_id", "amount", "currency"):
        if fact.get(k) is not None:
            row[k] = fact[k]
    try:
        db.table("card_subscriptions").upsert(row, on_conflict="subscription_id").execute()
        return "saved"
    except Exception as e:  # noqa: BLE001 — pre-0037: the plan itself still follows
        log.warning("[paddle] card subscription %s not saved (run migration 0037): %s",
                    fact.get("subscription_id"), e)
        return "failed"


def _note_card_payment(db, fact: Dict[str, Any], user_id: str) -> None:
    """A payment names its subscription and customer. Keep them, so the owner
    can manage the card at once even before the subscription's own event lands."""
    if not fact.get("subscription_id"):
        return
    held = _card_row(db, fact["subscription_id"])
    row: Dict[str, Any] = {"subscription_id": fact["subscription_id"], "user_id": user_id,
                           "environment": paddle.environment() or "live"}
    if fact.get("customer_id"):
        row["customer_id"] = fact["customer_id"]
    if held is None:
        row.update(status="active", plan=fact.get("plan"), billing=fact.get("billing"),
                   currency=fact.get("currency"), period_end=_iso(fact.get("period_end")),
                   next_billed_at=_iso(fact.get("period_end")))
        price = paddle.price_for(fact.get("plan") or "", fact.get("billing") or "")
        if price:
            row["amount"] = price["amount"]
    try:
        db.table("card_subscriptions").upsert(row, on_conflict="subscription_id").execute()
    except Exception as e:  # noqa: BLE001 — pre-0037
        log.info("[paddle] card payment not noted on the subscription: %s", e)


def _profile_plan(db, user_id: str) -> Dict[str, Any]:
    res = (db.table("profiles").select("tier,tier_source,paid_until")
           .eq("id", user_id).limit(1).execute())
    return (getattr(res, "data", None) or [{}])[0]


def _follow_card_plan(db, user_id: str, plan: str) -> None:
    """The customer changed plan on their card subscription (Pro to Growth, or
    back): the account moves with it. Only an account paid up right now; a
    FIRST payment is granted by the payment itself, never by a subscription
    merely existing."""
    from datetime import datetime, timezone
    if plan not in PLAN_PRICES:
        return
    row = _profile_plan(db, user_id)
    until = entitlements._parse_ts(row.get("paid_until")) if row.get("paid_until") else None
    if (row.get("tier_source") != "payment" or until is None
            or until < datetime.now(timezone.utc) or row.get("tier") == plan):
        return
    db.table("profiles").update({"tier": plan, "subscription_tier": plan}).eq("id", user_id).execute()
    entitlements.invalidate(user_id)
    log.info("[paddle] %s moved to %s with their card plan", user_id, plan)


def _end_card_plan(db, user_id: str, fact: Dict[str, Any]) -> None:
    """A card plan cancelled before the end of what was paid (a refund, a
    cancellation on the spot, or Paddle giving up on a declined card) ends now.
    One cancelled at the end of its period needs nothing: the paid days run out
    by themselves. Never lengthens a plan."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    canceled = fact.get("canceled_at") or now
    end = fact.get("period_end")
    if end is None or canceled >= end - timedelta(hours=1):
        return
    row = _profile_plan(db, user_id)
    if row.get("tier_source") != "payment" or row.get("tier") != fact.get("plan"):
        return
    until = entitlements._parse_ts(row.get("paid_until")) if row.get("paid_until") else None
    # The plan reads Free once the week of grace after paid_until has passed,
    # so ending it at `canceled` means paid_until a week before.
    stop = canceled - timedelta(days=entitlements.GRACE_DAYS)
    if until is not None and until <= stop:
        return
    db.table("profiles").update({"paid_until": stop.isoformat()}).eq("id", user_id).execute()
    entitlements.invalidate(user_id)
    log.info("[paddle] card plan of %s ended early on %s", user_id, canceled.isoformat())


def _paddle_topup(db, fact: Dict[str, Any]) -> Dict[str, Any]:
    """Find clients credits bought by card (find_clients.TOPUPS): added once,
    by the payment's id, however often Paddle delivers it."""
    user_id = fact["user_id"] or _card_owner(db, fact["subscription_id"], fact["customer_id"])
    if not fact["transaction_id"] or not user_id:
        paddle.note_unmatched("top-up", fact["transaction_id"], f"account={user_id or 'unknown'}")
        return {"ok": True, "ignored": "unmatched"}
    if not _paddle_may_grant(db, user_id):
        log.warning("[paddle] sandbox top-up %s by %s not credited: not a tester",
                    fact["transaction_id"], user_id)
        return {"ok": True, "ignored": "a test payment by someone who is not testing"}
    try:
        added = find_clients.add_topup(db, user_id, fact["topup"], fact["transaction_id"],
                                       fact["amount"], fact["currency"])
    except Exception as e:  # noqa: BLE001 — paid and not credited: Paddle retries a 5xx
        log.error("[paddle] top-up %s for %s not credited: %s", fact["transaction_id"], user_id, e)
        raise HTTPException(status_code=500, detail="The credits could not be added; Paddle will retry.")
    if added:
        log.info("[paddle] %s bought %s Find clients credits (%s)", user_id, fact["topup"], fact["transaction_id"])
        try:
            amount = billing_api.money(float(fact["amount"] or 0), fact["currency"] or "USD")
            notify.record_notification(
                db, user_id, "find_clients_topup", f"{fact['topup']:,} businesses added",
                f"Your top-up of {amount} went through. Find clients can research and write to "
                f"{fact['topup']:,} more businesses, and they never run out.",
                "/dashboard/clients", {"payment": f"t-{fact['transaction_id']}"})
        except Exception as e:  # noqa: BLE001 — the credits stand either way
            log.info("[paddle] top-up note for %s not recorded: %s", user_id, e)
    return {"ok": True, "credited": fact["topup"], "already": not added}


def _paddle_payment(db, data: Dict[str, Any]) -> Dict[str, Any]:
    fact = paddle.transaction_fact(data, paddle.by_product(), paddle.topup_by_price())
    if fact["origin"] == "subscription_payment_method_change":
        return {"ok": True, "ignored": "a card change, not a payment"}
    if fact["topup"] and not fact["plan"]:
        return _paddle_topup(db, fact)
    if fact["subscription_id"] and fact["origin"] == "subscription_update":
        # A plan change was charged: what the subscription holds NOW is the
        # plan paid for, whatever lines the prorated bill carries.
        try:
            sub = paddle.get_subscription(fact["subscription_id"])
            hit = paddle.plan_of_items(sub.get("items"), paddle.by_product())
            if hit:
                fact["plan"], fact["billing"] = hit
        except paddle.PaddleError as e:
            log.warning("[paddle] could not read subscription %s: %s", fact["subscription_id"], e)
    user_id = fact["user_id"] or _card_owner(db, fact["subscription_id"], fact["customer_id"])
    if not fact["transaction_id"] or not user_id or not fact["plan"]:
        paddle.note_unmatched("payment", fact["transaction_id"],
                              f"account={user_id or 'unknown'} plan={fact['plan'] or 'unknown'}")
        return {"ok": True, "ignored": "unmatched"}
    if not _paddle_may_grant(db, user_id):
        log.warning("[paddle] sandbox payment %s by %s not granted: not a tester",
                    fact["transaction_id"], user_id)
        return {"ok": True, "ignored": "a test payment by someone who is not testing"}

    reference = fact["transaction_id"]
    rec = _load_subscription_payment(reference)
    if rec is not None and rec.get("status") == "refunded":
        return {"ok": True, "ignored": "a payment that was refunded"}
    if rec is None:
        rec = {"reference": reference, "network": "paddle", "plan": fact["plan"],
               "billing": fact["billing"], "amount": fact["amount"], "currency": fact["currency"],
               "user_id": user_id, "status": "pending", "granted": False, "created_at": time.time()}
        PAYMENTS[reference] = rec
        try:
            db.table("subscription_payments").insert({
                "reference": reference, "user_id": user_id, "network": "paddle",
                "plan": fact["plan"], "billing": fact["billing"], "amount": fact["amount"],
                "currency": fact["currency"], "status": "pending", "granted": False,
            }).execute()
        except Exception as e:  # noqa: BLE001 — a repeat delivery racing us, or pre-0033
            log.info("[paddle] payment %s not inserted: %s", reference, e)
            held = _load_subscription_payment(reference)
            rec = held or rec
    rec["period_end"] = fact["period_end"]
    _settle(rec, "successful")
    _note_card_payment(db, fact, user_id)
    if not rec.get("granted"):
        # A 200 here would tell Paddle the payment is dealt with while the
        # customer has paid for a plan they do not have. Paddle retries a 5xx.
        raise HTTPException(status_code=500, detail="The plan could not be switched on; Paddle will retry.")
    return {"ok": True, "granted": True}


def _paddle_subscription(db, data: Dict[str, Any], occurred_at) -> Dict[str, Any]:
    fact = paddle.subscription_fact(data, occurred_at, paddle.by_product())
    if not fact["subscription_id"]:
        return {"ok": True, "ignored": "no subscription id"}
    user_id = fact["user_id"] or _card_owner(db, fact["subscription_id"], fact["customer_id"])
    if not user_id:
        paddle.note_unmatched("subscription", fact["subscription_id"], "no account")
        return {"ok": True, "ignored": "unmatched"}
    if not _paddle_may_grant(db, user_id):
        return {"ok": True, "ignored": "a test subscription by someone who is not testing"}
    if _save_card_subscription(db, fact, user_id) == "stale":
        return {"ok": True, "ignored": "older than what we hold"}
    if fact["status"] == "active" and fact["plan"]:
        _follow_card_plan(db, user_id, fact["plan"])
    elif fact["status"] == "canceled":
        _end_card_plan(db, user_id, fact)
    entitlements.invalidate(user_id)
    return {"ok": True, "status": fact["status"]}


def _paddle_adjustment(db, data: Dict[str, Any]) -> Dict[str, Any]:
    """A refund or a chargeback. Once Paddle has approved a FULL one, the
    customer has that payment back: it reads Refunded on Plan & billing, and
    when it paid for the period running now the card plan stops at once. The
    Refund Policy promises exactly that: a refunded plan ends when the refund
    is made and does not renew again. Partial refunds change nothing."""
    from datetime import datetime, timezone
    fact = paddle.adjustment_fact(data)
    if (fact["action"] not in ("refund", "chargeback") or fact["status"] != "approved"
            or not fact["full"] or not fact["transaction_id"]):
        return {"ok": True, "ignored": f"{fact['action']} {fact['status']}"}
    txn = fact["transaction_id"]
    back = find_clients.refund_topup(db, txn)
    if back is not None:
        if not back["already"]:
            try:
                notify.record_notification(
                    db, back["user_id"], "find_clients_topup_refunded",
                    f"Refund made: {back['credits']:,} businesses",
                    f"Paddle has sent back your top-up of {back['credits']:,} businesses for Find clients, "
                    "so those credits are taken off what you have left.",
                    "/dashboard/clients", {"payment": f"t-{txn}"})
            except Exception as e:  # noqa: BLE001
                log.info("[paddle] top-up refund note not recorded: %s", e)
        return {"ok": True, "refunded": txn, "topup": back["credits"]}
    rec = _load_subscription_payment(txn)
    user_id = (rec or {}).get("user_id") or _card_owner(db, fact["subscription_id"], fact["customer_id"])
    if not user_id:
        paddle.note_unmatched("refund", txn, "no account")
        return {"ok": True, "ignored": "unmatched"}
    if rec is not None:
        rec["status"] = "refunded"
    try:
        db.table("subscription_payments").update({"status": "refunded"}).eq("reference", txn).execute()
    except Exception as e:  # noqa: BLE001 — pre-0037 the status cannot say "refunded" yet
        log.warning("[paddle] payment %s not marked refunded (run migration 0037): %s", txn, e)

    # Only the payment for the period running now ends the plan. Refunding an
    # older month (a mistake put right) leaves the current one alone.
    latest = None
    try:
        res = (db.table("subscription_payments").select("reference")
               .eq("user_id", user_id).eq("network", "paddle")
               .order("created_at", desc=True).limit(1).execute())
        latest = ((getattr(res, "data", None) or [{}])[0]).get("reference")
    except Exception as e:  # noqa: BLE001
        log.info("[paddle] latest card payment of %s unknown: %s", user_id, e)
    card = _card_row(db, fact["subscription_id"])
    ended = False
    if latest == txn and card:
        now = datetime.now(timezone.utc)
        sub_fact = None
        if card.get("status") in paddle.LIVE_STATUSES:
            try:
                sub_fact = paddle.subscription_fact(paddle.cancel_now(card["subscription_id"]), None,
                                                    paddle.by_product())
                _save_card_subscription(db, sub_fact, user_id)
            except paddle.PaddleError as e:
                log.warning("[paddle] could not stop %s after a refund: %s", card["subscription_id"], e)
        # The period the refunded payment covered, as we held it: a subscription
        # cancelled on the spot no longer has a current period to report.
        paid_to = entitlements._parse_ts(card["period_end"]) if card.get("period_end") else None
        _end_card_plan(db, user_id, {
            "canceled_at": now,
            "period_end": paid_to or (sub_fact or {}).get("period_end"),
            "plan": card.get("plan"),
        })
        ended = True
    entitlements.invalidate(user_id)
    try:
        amount = billing_api.money(float((rec or {}).get("amount") or 0), (rec or {}).get("currency") or "USD")
        what = "Chargeback" if fact["action"] == "chargeback" else "Refund made"
        notify.record_notification(
            db, user_id, "plan_payment_refunded", f"{what}: {amount}",
            (f"Paddle has sent back your card payment of {amount}. " if fact["action"] == "refund"
             else f"Your card payment of {amount} was reversed by your bank. ")
            + ("The card plan has stopped and the account is on Free. Your records all stay."
               if ended else "Your current plan is not affected."),
            "/dashboard/billing", {"payment": f"c-{txn}"})
    except Exception as e:  # noqa: BLE001 — the refund stands either way
        log.info("[paddle] refund note for %s not recorded: %s", user_id, e)
    return {"ok": True, "refunded": txn, "plan_ended": ended}


def _on_paddle_event(event: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(event.get("event_type") or "")
    data = event.get("data") or {}
    db = get_db()
    if db is None:
        # Paddle retries a failed delivery for days: better than a lost payment.
        raise HTTPException(status_code=503, detail="Persistence is not configured")
    paddle.ensure_setup()       # so a price made in the dashboard is recognised
    try:
        if kind == "transaction.completed":
            return _paddle_payment(db, data)
        if kind.startswith("subscription."):
            return _paddle_subscription(db, data, event.get("occurred_at"))
        if kind.startswith("adjustment."):
            return _paddle_adjustment(db, data)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — say so, and let Paddle try again
        log.error("[paddle] %s %s failed: %s", kind, data.get("id"), e)
        raise HTTPException(status_code=500, detail="The event could not be processed; Paddle will retry.")
    return {"ok": True, "ignored": kind}


@app.post("/payments/paddle/webhook")
async def paddle_webhook(request: Request):
    """Paddle tells us about card payments and card plans here. Every request
    must be signed with the webhook's secret: unsigned, anyone could post
    "paid" and take a plan."""
    from starlette.concurrency import run_in_threadpool

    raw = await request.body()
    header = request.headers.get("paddle-signature")
    secret = await run_in_threadpool(paddle.webhook_secret)
    if not secret:
        raise HTTPException(status_code=503, detail="Card payments are not set up on this server.")
    ok = paddle.verify_signature(raw, header, secret)
    if not ok and header:
        # The secret may have been rotated in the Paddle dashboard since we read it.
        fresh = await run_in_threadpool(paddle.webhook_secret, True)
        ok = bool(fresh) and fresh != secret and paddle.verify_signature(raw, header, fresh)
    if not ok:
        raise HTTPException(status_code=401, detail="Invalid Paddle signature")
    try:
        event = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="The body is not JSON")
    return await run_in_threadpool(_on_paddle_event, event)


# Going live: Paddle refuses every checkout on a website it has not approved,
# so until it has, the card option is shown to ADMINS ONLY and customers are
# never handed a button that cannot work. Paddle's checkout-domains API says
# whether the website is approved (paddle.domain_status), and the moment it is,
# cards open to everyone by themselves. If the API key cannot read that, we
# fall back to the older signal: a real card payment has gone through, so the
# checkout plainly works. PADDLE_OPEN=1 opens it regardless. A sandbox key
# never opens to customers: test cards work for anyone.
_CARDS_OPEN: Dict[str, Any] = {"open": False, "checked": 0.0}


def _cards_open_to_all() -> bool:
    if paddle.environment() != "live":
        return False
    if os.environ.get("PADDLE_OPEN", "").strip().lower() in ("1", "true", "yes"):
        return True
    domain = paddle.domain_status()
    if domain["readable"]:
        return bool(domain["approved"])
    if _CARDS_OPEN["open"] or time.time() - _CARDS_OPEN["checked"] < 60:
        return _CARDS_OPEN["open"]
    _CARDS_OPEN["checked"] = time.time()
    db = get_db()
    if db is None:
        return False
    try:
        res = (db.table("card_subscriptions").select("subscription_id")
               .eq("environment", "live").limit(1).execute())
        _CARDS_OPEN["open"] = bool(getattr(res, "data", None))
    except Exception as e:  # noqa: BLE001 — pre-0037: nobody has paid by card
        log.info("[paddle] could not tell whether cards are open: %s", e)
    return _CARDS_OPEN["open"]


def _card_setup_note() -> str:
    """What is left to do, in one sentence, for /health/setup."""
    st = paddle.status()
    if not st["ready"]:
        return st["note"]
    if st["environment"] == "sandbox":
        return "Sandbox (test) key: the card option is shown to admins only."
    domain = paddle.domain_status()
    if _cards_open_to_all():
        return f"Ready, and every customer can pay by card. {domain['note']}".strip()
    if domain["readable"]:
        return (f"Ready on our side, shown to admins only. {domain['note']} Paddle refuses "
                "every checkout until then, so customers are not offered cards yet.")
    return ("Ready, and shown to admins only. Buy a plan by card yourself (refund it after "
            "if you like): once that payment goes through, every customer sees the card "
            "option. Or set PADDLE_OPEN=1.")


@app.get("/payments/paddle/config")
def paddle_config():
    """What the website needs to offer card payments. Public: the checkout
    token is public by design and the prices are on the pricing page.
    testers_only: only admins are shown the card option (a sandbox key, or a
    live one before its first real payment); stage says which."""
    st = paddle.status()
    if not st["configured"]:
        return {"enabled": False, "environment": None, "prices": {}, "testers_only": False,
                "stage": "off"}
    if not st["ready"]:
        st = paddle.ensure_setup()
    ready = bool(st["ready"])
    open_to_all = ready and _cards_open_to_all()
    domain = paddle.domain_status() if ready and st["environment"] == "live" else None
    return {"enabled": ready, "environment": st["environment"],
            "client_token": paddle.client_token() if ready else None,
            "prices": paddle.card_prices() if ready else {},
            "testers_only": not open_to_all,
            "stage": ("open" if open_to_all
                      else "setting_up" if not ready
                      else "sandbox" if st["environment"] == "sandbox"
                      else "waiting_for_website_approval" if domain and domain["readable"]
                      else "admins_until_first_payment")}


class CardPlanRequest(BaseModel):
    plan: str
    billing: str = "monthly"
    confirm: bool = False


def _card_plan_choice(body: CardPlanRequest) -> tuple:
    plan = (body.plan or "").lower()
    if plan not in PLAN_PRICES:
        raise HTTPException(status_code=400, detail="plan must be 'pro', 'proplus' or 'growth'")
    return plan, ("annual" if body.billing == "annual" else "monthly")


def _live_card_plan(db, user_id: str) -> Optional[Dict[str, Any]]:
    card = billing_api.card_plan_of(db, user_id, paddle.environment())
    return card if card and card.get("status") in paddle.LIVE_STATUSES else None


@app.post("/payments/paddle/checkout")
def paddle_checkout(body: CardPlanRequest, user_id: str = Depends(require_user)):
    """Start a card checkout for the caller's own account. The transaction is
    made here, so the price and the account it pays for are the server's to
    decide; the browser only opens it."""
    plan, billing = _card_plan_choice(body)
    st = paddle.ensure_setup()
    if not st["ready"]:
        raise HTTPException(status_code=503, detail="Card payments are not switched on yet. "
                                                    "Please pay with mobile money for now.")
    db = _require_db()
    if not _paddle_may_grant(db, user_id):
        raise HTTPException(status_code=403, detail="Card payments are still being tested and are "
                                                    "not open yet. Please pay with mobile money.")
    card = _live_card_plan(db, user_id)
    if card:
        raise HTTPException(status_code=409, detail="You already pay for AI-BOS by card. Change your "
                                                    "plan from Plan & billing instead.")
    prof = (db.table("profiles").select("email,contact_email").eq("id", user_id)
            .limit(1).execute())
    row = (getattr(prof, "data", None) or [{}])[0]
    held = billing_api.card_plan_of(db, user_id, paddle.environment()) or {}
    customer_id = held.get("customer_id") or paddle.find_or_create_customer(
        row.get("contact_email") or row.get("email") or "", user_id)
    try:
        out = paddle.create_checkout(user_id, plan, billing, customer_id)
    except paddle.PaddleError as e:
        log.warning("[paddle] checkout for %s failed: %s", user_id, e)
        if not paddle.status()["ready"]:
            raise HTTPException(status_code=503, detail="Card payments are not available right now. "
                                                        "Please pay with mobile money.")
        raise HTTPException(status_code=502, detail="Paddle could not start the card checkout just "
                                                    "now. Please try again in a minute.")
    return {"ok": True, **out, "plan": plan, "billing": billing,
            "client_token": paddle.client_token(), "environment": paddle.environment()}


class TopupRequest(BaseModel):
    credits: int


@app.post("/payments/paddle/topup")
def paddle_topup(body: TopupRequest, ctx: membership.Context = Depends(membership.require_owner)):
    """Buy Find clients credits by card, once, on any plan: Explee's top-up.
    They go to the business's account (the owner's), whoever is signed in
    to it. The transaction is made here, so the price and the account it
    pays for are the server's to decide; the browser only opens it."""
    credits = int(body.credits or 0)
    if credits not in find_clients.TOPUPS:
        raise HTTPException(status_code=400, detail="Choose one of the top-ups: "
                            + ", ".join(f"{c:,} businesses" for c in sorted(find_clients.TOPUPS)) + ".")
    st = paddle.ensure_setup()
    if not st["ready"]:
        raise HTTPException(status_code=503, detail="Card payments are not switched on yet. "
                                                    "Try again later.")
    db = _require_db()
    user_id = ctx.tenant
    if not _paddle_may_grant(db, user_id):
        raise HTTPException(status_code=403, detail="Card payments are still being tested and are "
                                                    "not open yet.")
    prof = (db.table("profiles").select("email,contact_email").eq("id", user_id)
            .limit(1).execute())
    row = (getattr(prof, "data", None) or [{}])[0]
    held = billing_api.card_plan_of(db, user_id, paddle.environment()) or {}
    customer_id = held.get("customer_id") or paddle.find_or_create_customer(
        row.get("contact_email") or row.get("email") or "", user_id)
    try:
        out = paddle.create_topup_checkout(user_id, credits, customer_id)
    except paddle.PaddleError as e:
        log.warning("[paddle] top-up checkout for %s failed: %s", user_id, e)
        raise HTTPException(status_code=502, detail="Paddle could not start the card checkout just "
                                                    "now. Please try again in a minute.")
    return {"ok": True, **out, "client_token": paddle.client_token(), "environment": paddle.environment()}


@app.post("/payments/paddle/change")
def paddle_change(body: CardPlanRequest, user_id: str = Depends(require_user)):
    """Move a card plan to another plan or period. Without `confirm` it only
    says what it would cost now; with it, Paddle charges the difference (or
    keeps the unused part as credit) and the account moves at once."""
    plan, billing = _card_plan_choice(body)
    db = _require_db()
    card = _live_card_plan(db, user_id)
    if not card or card.get("status") not in ("active", "trialing"):
        raise HTTPException(status_code=404, detail="There is no card plan on this account to change.")
    if card.get("plan") == plan and card.get("billing") == billing:
        raise HTTPException(status_code=400, detail="That is already your plan.")
    try:
        result = paddle.change_plan(card["subscription_id"], plan, billing, preview=not body.confirm)
    except paddle.PaddleError as e:
        log.warning("[paddle] plan change for %s failed: %s", user_id, e)
        declined = "declin" in str(e).lower() or "payment" in str(e.code or "")
        raise HTTPException(status_code=402 if declined else 502, detail=(
            "Your card was declined, so the plan was not changed. Update your card and try again."
            if declined else "Paddle could not change the plan just now. Nothing was changed. "
                             "Please try again in a minute."))
    if not body.confirm:
        return {"ok": True, "preview": paddle.change_summary(result)}
    fact = paddle.subscription_fact(result, None, paddle.by_product())
    _save_card_subscription(db, fact, user_id)
    if fact["status"] == "active" and fact["plan"]:
        _follow_card_plan(db, user_id, fact["plan"])
    entitlements.invalidate(user_id)
    return {"ok": True, "plan": fact["plan"], "billing": fact["billing"]}


@app.post("/payments/paddle/cancel")
def paddle_cancel(user_id: str = Depends(require_user)):
    """Stop the card plan renewing. It stays on until the end of what is paid."""
    db = _require_db()
    card = _live_card_plan(db, user_id)
    if not card:
        raise HTTPException(status_code=404, detail="There is no card plan on this account.")
    if card.get("cancel_at"):
        return {"ok": True, "ends_on": card["cancel_at"]}
    try:
        result = paddle.cancel_at_period_end(card["subscription_id"])
    except paddle.PaddleError as e:
        log.warning("[paddle] cancel for %s failed: %s", user_id, e)
        raise HTTPException(status_code=502, detail="Paddle could not cancel the renewal just now. "
                                                    "Nothing was changed. Please try again in a minute.")
    fact = paddle.subscription_fact(result, None, paddle.by_product())
    _save_card_subscription(db, fact, user_id)
    return {"ok": True, "ends_on": _iso(fact["cancel_at"])}


@app.post("/payments/paddle/keep")
def paddle_keep(user_id: str = Depends(require_user)):
    """Undo a cancelled renewal before it takes effect."""
    db = _require_db()
    card = _live_card_plan(db, user_id)
    if not card or not card.get("cancel_at"):
        raise HTTPException(status_code=404, detail="There is no cancelled card plan to keep.")
    try:
        result = paddle.keep_subscription(card["subscription_id"])
    except paddle.PaddleError as e:
        log.warning("[paddle] keep for %s failed: %s", user_id, e)
        raise HTTPException(status_code=502, detail="Paddle could not keep the plan just now. "
                                                    "Please try again in a minute.")
    fact = paddle.subscription_fact(result, None, paddle.by_product())
    _save_card_subscription(db, fact, user_id)
    return {"ok": True, "renews_on": _iso(fact["next_billed_at"])}


@app.post("/payments/paddle/portal")
def paddle_portal(user_id: str = Depends(require_user)):
    """A link into Paddle's own page for this customer: change the card, see
    every invoice. The link is short-lived, so it is made fresh each time."""
    db = _require_db()
    card = billing_api.card_plan_of(db, user_id, paddle.environment())
    if not card or not card.get("customer_id"):
        raise HTTPException(status_code=404, detail="There is no card on this account.")
    try:
        url = paddle.portal_url(card["customer_id"], [card.get("subscription_id")])
    except paddle.PaddleError as e:
        log.warning("[paddle] portal for %s failed: %s", user_id, e)
        url = None
    if not url:
        raise HTTPException(status_code=502, detail="Paddle could not open your card page just now. "
                                                    "Please try again in a minute.")
    return {"ok": True, "url": url}


# ── Morning Brief delivery (notify.py — ready-for-keys like payments) ────────

@app.get("/notify/config")
def notify_config():
    """Which delivery channels are live. Booleans only — safe to expose."""
    return {"email": notify.email_enabled(), "whatsapp": notify.whatsapp_enabled()}


@app.get("/notify/reach")
def notify_reach(ctx: membership.Context = Depends(membership.require_context)):
    """Would a booking alert actually reach you?

    /health/setup answers whether the KEY is set. This answers the other half:
    whether there is an address on the profile to send to. A key set against a
    profile with no email address is indistinguishable, from the outside, from
    no key at all — both record the booking and send nothing.
    """
    db = _require_db()
    return {"ok": True, **notify.reach(db, ctx.tenant)}


@app.post("/notify/dispatch-briefs")
def notify_dispatch(x_cron_secret: Optional[str] = Header(default=None)):
    """
    Send the Morning Brief to every opted-in, entitled user. Called by the
    scheduled cron ONLY — must present CRON_SECRET; without it (or if none is
    configured) the call is rejected, so nobody can trigger a mass send.
    """
    if not _secret_ok(os.environ.get("CRON_SECRET"), x_cron_secret):
        raise HTTPException(status_code=403, detail="Invalid cron secret")
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Persistence is not configured")
    return notify.dispatch_briefs(db)


@app.post("/notify/test-whatsapp")
def notify_test_whatsapp(ctx: membership.Context = Depends(membership.require_context)):
    """Send the owner's own Morning Brief to their own WhatsApp, now.

    The only other way to see one is the 06:30 run, which goes to everyone who
    asked for it. This is the same brief to the number saved on the profile,
    for the owner only, and three a quarter hour: Meta charges for every
    template message. A refusal comes back in Meta's own words, which say what
    to fix (template not approved yet, no payment method, a wrong number).
    """
    if ctx.role != "owner":
        raise HTTPException(status_code=403,
                            detail="Only the owner can send the Morning Brief to WhatsApp.")
    entitlements.require_feature(ctx.tenant, "morning_brief")
    if not notify.whatsapp_enabled():
        raise HTTPException(status_code=503,
                            detail="WhatsApp is not switched on yet. Your number is saved and "
                                   "the brief starts the morning it is.")
    allowed, retry = rate_limit.check(ctx.actor, "whatsapp_test", 3, 900)
    if not allowed:
        raise HTTPException(status_code=429,
                            detail=f"Three tests is plenty for now. Try again in about "
                                   f"{max(1, retry // 60)} minutes.",
                            headers={"Retry-After": str(retry)})
    db = _require_db()
    rows = getattr(db.table("profiles").select("whatsapp_number, business_name")
                   .eq("id", ctx.tenant).limit(1).execute(), "data", None) or []
    prof = rows[0] if rows else {}
    number = notify.wa_number(prof.get("whatsapp_number"))
    if not number:
        raise HTTPException(status_code=400,
                            detail="Save your WhatsApp number with its country code first, "
                                   "for example +260 977 123 456.")
    # The 06:30 run's brief exactly: the owner's default books.
    brief = notify.compose_brief(db, ctx.tenant, prof.get("business_name"))
    if brief is None:
        raise HTTPException(status_code=409,
                            detail="Nothing is recorded yet, so there is no brief to send. "
                                   "Record a sale or an expense, then try again.")
    why: list[str] = []
    if not notify.send_brief_whatsapp(number, prof.get("business_name"), *brief, errors=why):
        raise HTTPException(status_code=502,
                            detail="WhatsApp did not take it. " + (why[0] if why else "Try again in a minute."))
    return {"ok": True, "to": number[-3:]}


@app.get("/brief/spoken")
def brief_spoken(ctx: membership.Context = Depends(membership.require_context)):
    """The brief AI-BOS reads aloud when the owner presses Talk (spoken_brief.py).

    The emailed Morning Brief's own lines and plan rules, the next two days of
    the schedule, and "What would you like me to handle first?". Staff hear
    the schedule only. No model call, so it costs nothing and never invents a
    number; `speech` is the same text in words a voice reads properly."""
    import spoken_brief
    db = _require_db()
    name = None
    try:
        rows = getattr(db.table("profiles").select("business_name")
                       .eq("id", ctx.tenant).limit(1).execute(), "data", None) or []
        name = (rows[0].get("business_name") if rows else None) or None
    except Exception as e:  # noqa: BLE001: the brief goes on without the name
        logger.info("spoken brief: no business name for %s: %s", ctx.tenant, e)
    return spoken_brief.compose(db, ctx.tenant, ctx.role, ctx.business_id, name)


# ── Jobs AI-BOS does (actions.py, migration 0047): AI-BOS as Jarvis, phase 2 ────
# The chat asks for jobs through its tools; these routes are the owner's
# answers (yes, no, undo), the record of what AI-BOS did, and the earned
# "do these yourself" switch. Owner only: staff and the accountant ask for
# nothing in phase 2.

class ActionRequest(BaseModel):
    kind: str
    args: Dict[str, Any] = {}
    talk: Optional[bool] = None


class AutopilotRequest(BaseModel):
    kind: str
    on: bool


def _action_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except actions_api.NotReady:
        raise HTTPException(status_code=503, detail=actions_api.NOT_READY)
    except actions_api.ActionError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/actions")
def propose_action(req: ActionRequest, ctx: membership.Context = Depends(membership.require_owner)):
    """Ask for a job without the model: the chat's own "sold 3 crates for K360"
    goes through here, so its yeses count towards automatic like any other."""
    entitlements.require_feature(ctx.tenant, "chat_actions")
    db = _require_db()
    return {"ok": True, "action": _action_call(
        actions_api.propose, db, ctx.tenant, ctx.actor, ctx.business_id, req.kind, req.args,
        source="talk" if req.talk else "chat")}


@app.get("/actions")
def list_actions(status: Optional[str] = Query(None), limit: int = Query(30, ge=1, le=100),
                 ctx: membership.Context = Depends(membership.require_owner)):
    """What AI-BOS did lately, newest first; status=waiting is what needs the owner."""
    db = _require_db()
    return {"ok": True, **_action_call(actions_api.listing, db, ctx.tenant, ctx.business_id,
                                       status=status, limit=limit)}


@app.get("/actions/autopilot")
def get_autopilot(ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    return {"ok": True, **_action_call(actions_api.autopilot_state, db, ctx.tenant, ctx.business_id)}


@app.post("/actions/autopilot")
def set_autopilot(req: AutopilotRequest, ctx: membership.Context = Depends(membership.require_owner)):
    """Switch a kind of job to automatic (only once earned) or back to asking."""
    db = _require_db()
    return {"ok": True, **_action_call(actions_api.set_autopilot, db, ctx.tenant, ctx.business_id,
                                       req.kind, req.on)}


@app.post("/actions/{action_id}/approve")
def approve_action(action_id: str, ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    return {"ok": True, "action": _action_call(actions_api.decide, db, ctx.tenant, ctx.actor,
                                               action_id, True)}


@app.post("/actions/{action_id}/decline")
def decline_action(action_id: str, ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    return {"ok": True, "action": _action_call(actions_api.decide, db, ctx.tenant, ctx.actor,
                                               action_id, False)}


@app.post("/actions/{action_id}/undo")
def undo_action(action_id: str, ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    return {"ok": True, "action": _action_call(actions_api.undo, db, ctx.tenant, ctx.actor, action_id)}


# ── The workers (workers.py): AI-BOS as Jarvis, phase 3 ────────────────────────
# Six workers look through the books every few hours (run_hourly_jobs) and put
# what they find forward as jobs waiting for the owner's yes: the "Needs you"
# list, which is GET /actions?status=waiting. These two routes are the roster
# and the owner's "check now".

@app.get("/workers")
def get_workers(ctx: membership.Context = Depends(membership.require_owner)):
    """Each worker, what it looks after, and what it has waiting for the owner."""
    db = _require_db()
    return {"ok": True, **_action_call(workers_api.roster, db, ctx.tenant, ctx.business_id)}


@app.post("/workers/run")
def run_workers_now(ctx: membership.Context = Depends(membership.require_owner)):
    """Look through the books now instead of waiting for the next pass."""
    entitlements.require_feature(ctx.tenant, "chat_actions")
    db = _require_db()
    return {"ok": True, **_action_call(workers_api.run_now, db, ctx.tenant, ctx.business_id)}


# ── AI-BOS auto (17 Nov 2026): the switch at the top of every page ─────────────
# On: the team looks every hour and the safe jobs do themselves, each with an
# Undo (actions.AUTO_*). Anything that goes to another person, marks money
# paid, settles tax, refunds or is over the limit still waits for a yes.

class AutoRequest(BaseModel):
    on: bool


@app.get("/auto")
def get_auto(ctx: membership.Context = Depends(membership.require_owner)):
    """Whether AI-BOS auto is on, its limit, what it does and what it still asks.
    available is False on a plan without the team; ready is False before 0047."""
    if not entitlements.can_access(entitlements.tier_detail(ctx.tenant)["tier"], "chat_actions"):
        return {"ok": True, "available": False, "ready": True, "on": False}
    db = _require_db()
    try:
        return {"ok": True, "available": True, "ready": True,
                **actions_api.auto_state(db, ctx.tenant, ctx.business_id)}
    except actions_api.NotReady:
        return {"ok": True, "available": True, "ready": False, "on": False}


@app.post("/auto")
def set_auto(req: AutoRequest, ctx: membership.Context = Depends(membership.require_owner)):
    entitlements.require_feature(ctx.tenant, "chat_actions")
    db = _require_db()
    state = _action_call(actions_api.set_auto, db, ctx.tenant, ctx.business_id, req.on)
    if req.on:
        # Look straight away: the owner switched it on to see it work.
        try:
            workers_api.run_now(db, ctx.tenant, ctx.business_id)
        except Exception as e:  # noqa: BLE001 - the switch is on either way
            log.warning("[auto] first pass for %s: %s", ctx.tenant, e)
    return {"ok": True, "available": True, "ready": True, **state}


@app.get("/auto/preview")
def preview_auto(ctx: membership.Context = Depends(membership.require_owner)):
    """What the team would find in these books now, as counts. Writes nothing."""
    db = _require_db()
    return {"ok": True, **workers_api.preview(db, ctx.tenant, ctx.business_id)}


# ══════════════════════════════════════════════════════════════════════════════
# EVOLUTION SPINE — Business Events + Digital Twin
# (Directive Initiatives 5, 11, 12 · ADR-001 · RFC-001)
#
# Every endpoint here is tenant-scoped: user_id comes ONLY from the verified
# Supabase JWT (Depends(require_user)), never from the request body. All inputs
# flow through the Nervous-System pipeline (nervous.ingest); nothing bypasses it.
# These routes are additive — the file-analysis endpoints above are unchanged.
# ══════════════════════════════════════════════════════════════════════════════

def _require_db():
    db = get_db()
    if db is None:
        raise HTTPException(
            status_code=503,
            detail="Persistence is not configured (SUPABASE_URL / SUPABASE_SERVICE_KEY). "
                   "The event pipeline is unavailable.",
        )
    return db


class ClassifyRequest(BaseModel):
    text: str
    currency: str = "ZMW"


@app.post("/events/classify")
def classify_activity(req: ClassifyRequest,
                            user_id: str = Depends(rate_limit.limiter("classify", 40, 60))):
    """
    Record Business Activity (Initiative 1): turn free text into a PROPOSED event.
    Never persists — returns a proposal the user reviews/edits, then POSTs to /events.
    """
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Describe what happened, e.g. 'I sold 15 drinks for K150'.")
    if not llm.configured():
        raise HTTPException(status_code=503, detail=llm.not_configured_message())
    try:
        client = llm.client()
        completion = llm.chat_create(
            client,
            messages=nervous.classify_prompt(text, req.currency),
            max_tokens=400,
            temperature=0.1,
            stream=False,
        )
        proposal = nervous.parse_classification(completion.choices[0].message.content)
        return {"ok": True, "proposal": proposal, "input": text}
    except Exception as exc:  # noqa: BLE001
        logger.error("classify error: %s\n%s", exc, traceback.format_exc())
        raise HTTPException(status_code=500, detail=f"Could not interpret that: {type(exc).__name__}")


@app.post("/events")
def create_event(ev: nervous.EventIn, ctx: membership.Context = Depends(membership.require_write)):
    """Record one Business Activity into the tenant's books. Owner/staff only
    (accountants are read-only); staff events land pending (audit #27)."""
    db = _require_db()
    try:
        saved = nervous.ingest(db, ctx.tenant, ev, actor_role=ctx.role, actor_id=ctx.actor,
                               business_id=ctx.business_id)
        return {"ok": True, "event": saved}
    except nervous.PipelineError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as exc:  # noqa: BLE001
        logger.error("create_event error: %s\n%s", exc, traceback.format_exc())
        raise HTTPException(status_code=500, detail=f"Event error: {type(exc).__name__}: {exc}")


@app.post("/events/batch")
def create_events_batch(
    events: List[nervous.EventIn] = Body(..., embed=True),
    ctx: membership.Context = Depends(membership.require_write),
):
    """Bulk ingest (Excel/POS import). Partial success allowed (Initiative 2).
    Lands in the business the owner is looking at, not always the default."""
    db = _require_db()
    try:
        return {"ok": True, **nervous.ingest_batch(db, ctx.tenant, events,
                                                   business_id=ctx.business_id,
                                                   actor_role=ctx.role, actor_id=ctx.actor)}
    except Exception as exc:  # noqa: BLE001
        logger.error("create_events_batch error: %s\n%s", exc, traceback.format_exc())
        raise HTTPException(status_code=500, detail=f"Batch error: {type(exc).__name__}: {exc}")


@app.get("/events")
def get_events(
    ctx: membership.Context = Depends(membership.require_context),
    status: Optional[str] = Query(None),
    event_type: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    """Timeline read (Initiative 5): filter by status/type, newest first.
    Members read the tenant they belong to."""
    db = _require_db()
    rows = nervous.list_events(db, ctx.tenant, status=status, event_type=event_type,
                               limit=limit, offset=offset, business_id=ctx.business_id)
    return {"ok": True, "events": rows, "count": len(rows)}


@app.post("/events/{event_id}/confirm")
def confirm_event(event_id: str, ctx: membership.Context = Depends(membership.require_owner)):
    """Promote a pending event to confirmed. OWNER only — this is the trust
    gate: staff propose, the owner confirms (audit #27)."""
    db = _require_db()
    try:
        return {"ok": True, "event": nervous.confirm(db, ctx.tenant, event_id)}
    except nervous.PipelineError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.patch("/events/{event_id}")
def patch_event(
    event_id: str,
    patch: Dict[str, Any] = Body(...),
    ctx: membership.Context = Depends(membership.require_write),
):
    """Correct an event (Initiative 5). The diff is recorded for Business Memory.
    Staff may fix only their own entries still waiting for the owner."""
    db = _require_db()
    try:
        return {"ok": True, "event": nervous.correct(db, ctx.tenant, event_id, patch,
                                                      actor_role=ctx.role, actor_id=ctx.actor)}
    except nervous.PipelineError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/events/{event_id}")
def delete_event(event_id: str, ctx: membership.Context = Depends(membership.require_write),
                       reason: Optional[str] = Query(None)):
    """Soft-delete (void) an event — never hard-deleted (audit trail / rollback)."""
    db = _require_db()
    try:
        return {"ok": True, "event": nervous.void(db, ctx.tenant, event_id, reason,
                                                   actor_role=ctx.role, actor_id=ctx.actor)}
    except nervous.PipelineError as e:
        code = 404 if "not found" in str(e).lower() else 403
        raise HTTPException(status_code=code, detail=str(e))


class ResetRequest(BaseModel):
    confirm: str = ""                      # must be the literal word RESET
    source: Optional[str] = None           # e.g. 'excel' — flush only that producer's events
    wipe_memory: bool = False              # forget learned mappings/aliases too
    wipe_products: bool = False
    wipe_schedule: bool = False
    wipe_parties: bool = False             # forget auto-created customers/suppliers too
    reset_opening_cash: bool = False


def _forget_after_reset(db, ctx: "membership.Context", source: Optional[str]) -> None:
    """After Start fresh, forget what the wiped books were built from:
    - the "already imported" marks, or the same file brought back in after a
      reset is refused as a repeat although its rows are gone;
    - on a full reset, this business's latest till and customer analysis, or
      those reports would come back on the next visit (a "cleared" marker).
    Best-effort: the reset itself has already succeeded."""
    try:
        if source in (None, "excel", "csv"):
            (db.table("business_memory").delete().eq("user_id", ctx.tenant)
             .eq("kind", "excel_import").execute())
        if source is None:
            # A marker, not a delete: with nothing remembered, /analysis/latest
            # would fall back to the old file in the cabinet and bring the
            # wiped figures straight back. The next upload replaces it.
            from datetime import datetime, timezone
            for engine in ("engine3", "engine2"):
                memory.remember(db, ctx.tenant, _LATEST_KIND, _latest_key(engine, ctx.business_id),
                                {"cleared": True, "at": datetime.now(timezone.utc).isoformat()})
    except Exception as exc:  # noqa: BLE001
        logger.info("forget after reset skipped: %s", exc)


@app.post("/events/reset")
def reset_timeline(req: ResetRequest, ctx: membership.Context = Depends(membership.require_owner)):
    """
    Start afresh: delete the user's timeline (optionally scoped to one source,
    e.g. a bad Excel import) and rebuild the twin from what remains. Unlike
    per-event void this removes rows from the live log — hence the typed RESET
    confirmation — but they are first copied to business_events_archive
    (migration 0017) and recoverable by support for 30 days.
    """
    db = _require_db()
    if (req.confirm or "").strip().upper() != "RESET":
        raise HTTPException(status_code=400,
                            detail="Type RESET to confirm — this permanently deletes recorded data.")
    if req.source is not None and req.source not in nervous.SOURCES:
        raise HTTPException(status_code=400, detail=f"Unknown source '{req.source}'.")
    try:
        # The business the owner is looking at, and only that one.
        result = nervous.reset_business(
            db, ctx.tenant, source=req.source, wipe_memory=req.wipe_memory,
            wipe_products=req.wipe_products, wipe_schedule=req.wipe_schedule,
            wipe_parties=req.wipe_parties, reset_opening_cash=req.reset_opening_cash,
            business_id=ctx.business_id,
        )
        _forget_after_reset(db, ctx, req.source)
        return {"ok": True, **result}
    except Exception as exc:  # noqa: BLE001
        logger.error("reset_timeline error: %s\n%s", exc, traceback.format_exc())
        raise HTTPException(status_code=500, detail=f"Reset error: {type(exc).__name__}: {exc}")


# ── Ingestion: Excel → events & QR (Initiatives 2, 7) ─────────────────────────

def _load_import_table(content: bytes, filename: str, sheet: Optional[str] = None) -> tuple:
    """(df, sheet names, chosen sheet) for the Import screen, Excel OR CSV.

    The screen has always said "Excel (.xlsx/.xls) or CSV", but the preview only
    ever opened files as Excel workbooks, so every CSV failed with "Could not
    read that file: BadZipFile". A CSV is read with the separator sniffed (many
    exports use semicolons) and the usual encoding fallbacks."""
    ext = (filename or "").rsplit(".", 1)[-1].lower()
    if ext not in ("csv", "txt"):
        return _load_sheet(content, filename, sheet)
    last: Exception | None = None
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            df = pd.read_csv(io.BytesIO(content), encoding=enc, sep=None, engine="python")
            break
        except Exception as e:  # noqa: BLE001
            last = e
    else:
        raise ValueError(f"Could not read the CSV ({last}). Try saving it as CSV UTF-8.")
    df.dropna(how="all", inplace=True)
    df.dropna(axis=1, how="all", inplace=True)
    df.reset_index(drop=True, inplace=True)
    return df, [], None


def _json_safe_frame(df):
    """Blanks become null. `df.where(pd.notna(df), None)` does NOT do this for a
    number column: pandas turns the None straight back into NaN to keep the
    column numeric, and a response holding NaN cannot be sent. Any sheet with
    one empty cell in a column of numbers failed to preview with a server
    error. As plain objects first, the None stays None."""
    return df.astype(object).where(pd.notna(df), None)


@app.post("/events/excel/preview")
def excel_preview(
    file: UploadFile = File(...),
    sheet: Optional[str] = Query(None),
    ctx: membership.Context = Depends(membership.require_write),
):
    """Parse an uploaded spreadsheet and return columns, sample rows, and a
    suggested column→event-field mapping for the user to review (Initiative 2)."""
    _require_db()
    try:
        content = file.file.read()
        _enforce_upload_size(content)
        df, all_sheets, selected = _load_import_table(content, file.filename or "upload.xlsx", sheet)
        df = _json_safe_frame(df)
        cols = [str(c) for c in df.columns]
        rows = df.head(2000).to_dict(orient="records")
        # Prefer a remembered mapping template (Business Memory) when its columns
        # still fit this file; else fall back to the heuristic suggestion.
        suggestion = ingestion.excel_suggest_mapping(cols)
        remembered = (memory.recall(get_db(), ctx.tenant, "excel_mapping", "default") or {})
        if remembered and all(c in cols for c in remembered.values()):
            suggestion = {**suggestion, **remembered}
        return {
            "ok": True,
            "columns": cols,
            "rows": rows,
            "row_count": int(len(df)),
            "sheets": all_sheets,
            "active_sheet": selected,
            "suggestion": suggestion,
            "suggested_type": ingestion.suggest_default_type(suggestion),
            "summary_like": ingestion.looks_like_summary(cols),
            "event_types": list(nervous.EVENT_TYPES),
        }
    except HTTPException:
        raise                     # preserve 413 (too large) etc.
    except Exception as exc:  # noqa: BLE001
        logger.error("excel_preview error: %s\n%s", exc, traceback.format_exc())
        raise HTTPException(status_code=400, detail=f"Could not read that file: {type(exc).__name__}")


class ExcelCommitRequest(BaseModel):
    rows: List[Dict[str, Any]]
    mapping: Dict[str, str]
    defaults: Dict[str, Any] = {}


@app.post("/events/excel/commit")
def excel_commit(req: ExcelCommitRequest, ctx: membership.Context = Depends(membership.require_write)):
    """Map reviewed rows → events and bulk-ingest (partial import; per-row errors).
    Into the business being looked at: this used to write every import into the
    default business whichever one the owner had switched to."""
    db = _require_db()
    events, map_errors = ingestion.rows_to_events(req.rows, req.mapping, req.defaults)
    result = nervous.ingest_batch(db, ctx.tenant, events, business_id=ctx.business_id,
                                  actor_role=ctx.role, actor_id=ctx.actor)
    # Surface mapping errors alongside pipeline errors so nothing is silently dropped.
    result["errors"] = _errors_by_row(len(req.rows), map_errors, result.get("errors", []))
    result["error_count"] = len(result["errors"])
    # Remember this column mapping (Business Memory) so the next import auto-fills it.
    if req.mapping:
        memory.remember(db, ctx.tenant, "excel_mapping", "default", req.mapping)
    return {"ok": True, **result}


def _errors_by_row(row_count: int, map_errors: list, batch_errors: list) -> list:
    """Every skipped row named by its row in the sheet.

    A batch error counts events, not rows: once one row had failed mapping,
    "Row 12" pointed at the wrong line of the spreadsheet. Events are built in
    row order from the rows that mapped, so the n-th event is the n-th of those."""
    failed = {e.get("row") for e in map_errors}
    event_rows = [i for i in range(row_count) if i not in failed]
    out = list(map_errors)
    for e in batch_errors:
        i = e.get("index")
        row = event_rows[i] if isinstance(i, int) and 0 <= i < len(event_rows) else None
        out.append({"row": row, "error": e.get("error")} if row is not None else e)
    return sorted(out, key=lambda e: e.get("row", e.get("index", 0)) or 0)


def _import_fingerprint(content: bytes, sheet: Optional[str], business_id: Optional[str]) -> str:
    """Same file, same sheet, same books: the import that would double the history."""
    h = hashlib.sha256(content)
    h.update(f"|{sheet or ''}|{business_id or ''}".encode())
    return h.hexdigest()[:32]


@app.post("/events/excel/commit-file")
def excel_commit_file(
    file: UploadFile = File(...),
    mapping: str = Form(...),
    defaults: str = Form("{}"),
    sheet: Optional[str] = Form(None),
    force: bool = Form(False),
    ctx: membership.Context = Depends(membership.require_write),
):
    """Import EVERY row of the file, read here from the file itself.

    The screen used to send back the rows the preview had given it, and the
    preview only ever gives the first 2,000. The button said "Import 5,000 rows"
    and the other 3,000 were silently never recorded. Sending the file again
    also keeps the request inside what the web proxy will carry, where a
    history's worth of rows as JSON would not.

    The same file imported twice into the same books doubled every figure, so a
    repeat is refused (409) unless the owner confirms it with force."""
    db = _require_db()
    try:
        mapping_d = json.loads(mapping or "{}")
        defaults_d = json.loads(defaults or "{}")
        if not isinstance(mapping_d, dict) or not isinstance(defaults_d, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="mapping and defaults must be JSON objects.")
    content = file.file.read()
    _enforce_upload_size(content)
    try:
        df, _sheets, selected = _load_import_table(content, file.filename or "upload.xlsx", sheet)
    except Exception as exc:  # noqa: BLE001
        logger.error("excel_commit_file read error: %s", exc)
        raise HTTPException(status_code=400, detail=f"Could not read that file: {type(exc).__name__}")

    fingerprint = _import_fingerprint(content, selected, ctx.business_id)
    before = memory.recall(db, ctx.tenant, "excel_import", fingerprint)
    if before and not force:
        raise HTTPException(status_code=409, detail={
            "code": "already_imported",
            "message": "This file has already been imported into these books. Importing it again records every row a second time.",
            "imported_at": before.get("at"), "saved_count": before.get("saved"),
        })

    rows = _json_safe_frame(df).to_dict(orient="records")
    events, map_errors = ingestion.rows_to_events(rows, mapping_d, defaults_d)
    # Every figure keeps the file, sheet and row it came from, so any amount
    # in the books can be traced back to the line someone typed.
    for ev in events:
        ev.payload.update({"source_file": (file.filename or "")[:120], "source_sheet": str(selected or "")[:60],
                           "import_id": fingerprint[:16]})
    result = nervous.ingest_batch(db, ctx.tenant, events, business_id=ctx.business_id,
                                  actor_role=ctx.role, actor_id=ctx.actor)
    result["errors"] = _errors_by_row(len(rows), map_errors, result.get("errors", []))
    result["error_count"] = len(result["errors"])
    if mapping_d:
        memory.remember(db, ctx.tenant, "excel_mapping", "default", mapping_d)
    if result.get("saved_count"):
        from datetime import datetime, timezone
        memory.remember(db, ctx.tenant, "excel_import", fingerprint, {
            "at": datetime.now(timezone.utc).isoformat(), "saved": result.get("saved_count"),
            "file": (file.filename or "")[:120], "rows": len(rows)})
    # Not the saved rows themselves: for a big history that list alone outgrew
    # what the web proxy can carry back, and the screen needs only the counts.
    result.pop("saved", None)
    result["errors"] = result["errors"][:200]
    return {"ok": True, "row_count": len(rows), **result}


class QrRequest(BaseModel):
    payload: str
    currency: str = "ZMW"


# ── Documents: read EVERY sheet, decide where each table belongs ──────────────
# The old import read one sheet and assumed row 1 was the header. These two
# routes replace that with: scan the whole file → say what each table is → ask
# about what only the owner can know → import the lot in one go.

PREVIEW_ROWS_PER_TABLE = 25        # what travels back to the screen
MAX_QUESTIONS = 40


def _business_context(db, ctx, default_type: str = "Expense") -> dict:
    """Who and what this business already has on file, for matching rows against.

    Read once per import rather than per row: a thousand-row sheet would
    otherwise be a thousand round trips to the database."""
    def safe(fn, *a, **kw):
        try:
            return fn(*a, **kw) or []
        except Exception as exc:  # noqa: BLE001 — a missing table never fails an import
            logger.info("import context: %s unavailable (%s)", getattr(fn, "__name__", fn), exc)
            return []
    return {
        "employees": [{"id": e.get("id"), "name": e.get("name"), "status": e.get("status")}
                      for e in safe(payroll_api.list_employees, db, ctx.tenant)],
        "products": [{"id": p.get("id"), "name": p.get("name"), "sku": p.get("sku"),
                      "category": p.get("category"), "supplier": p.get("supplier")}
                     for p in safe(products_api.list_products, db, ctx.tenant,
                                   business_id=ctx.business_id)],
        "parties": [{"id": p.get("id"), "name": p.get("name"), "kind": p.get("kind")}
                    for p in safe(parties_api.list_parties, db, ctx.tenant,
                                  business_id=ctx.business_id)],
        "default_type": default_type,
    }


def _record_from_answers(db, ctx, answers: dict) -> dict:
    """Actually put the new workers and products on file, before matching begins.

    The owner answering "yes, that was Chanda's wages" has told AI-BOS something
    it did not know. Labelling this one import with her name and then forgetting
    her means being asked the same question on the next file, and the file after
    that, and a wage that hangs off nobody. Recording her means the payment
    attaches to a real worker, her PAYE and NAPSA are worked out from here on,
    and every later import matches her without being asked again.

    Never fails the import: if a record cannot be created the answer still
    labels the rows, which is what it did before."""
    made: dict = {"employees": [], "products": []}
    if not answers:
        return made

    def existing(fn, *a, **kw) -> dict:
        try:
            return {attach._norm(r.get("name")): r for r in (fn(*a, **kw) or [])}
        except Exception as exc:  # noqa: BLE001
            logger.info("import: could not read existing records (%s)", exc)
            return {}

    emps = existing(payroll_api.list_employees, db, ctx.tenant)
    prods = existing(products_api.list_products, db, ctx.tenant, business_id=ctx.business_id)

    for ans in answers.values():
        if not isinstance(ans, dict):
            continue
        action = ans.get("action")

        if action == "add_worker" and ans.get("employee_name") and not ans.get("employee_id"):
            name = str(ans["employee_name"]).strip()[:120]
            key = attach._norm(name)
            if key in emps:                       # already on the register under that name
                ans["employee_id"] = emps[key].get("id")
                continue
            try:
                row = payroll_api.create_employee(db, ctx.tenant, {"name": name, "status": "active"})
                ans["employee_id"] = row.get("id")
                emps[key] = row
                made["employees"].append(name)
            except Exception as exc:  # noqa: BLE001
                logger.info("import: could not add worker %r (%s)", name, exc)

        elif action == "add_product" and ans.get("product_name") and not ans.get("product_id"):
            name = str(ans["product_name"]).strip()[:120]
            key = attach._norm(name)
            if key in prods:
                ans["product_id"] = prods[key].get("id")
                continue
            try:
                row = products_api.create_product(
                    db, ctx.tenant, {"name": name, "category": ans.get("category") or "stock"},
                    business_id=ctx.business_id)
                ans["product_id"] = row.get("id")
                prods[key] = row
                made["products"].append(name)
            except Exception as exc:  # noqa: BLE001
                logger.info("import: could not add product %r (%s)", name, exc)

    return made


def _scan_and_plan(content: bytes, filename: str, use_ai: bool) -> tuple:
    try:
        scanned = sheetscan.scan(content, filename)
    except Exception as exc:  # noqa: BLE001
        logger.error("document scan error: %s\n%s", exc, traceback.format_exc())
        raise HTTPException(status_code=400, detail=f"Could not read that file: {exc}")
    if not scanned["tables"]:
        raise HTTPException(status_code=400, detail=(
            "AI-BOS opened the file but found no table of figures in it. "
            "Check the sheet has column headings and rows underneath them."))
    # The AI-BOS workbook's own sheets are known by their headings and filed
    # exactly. When every table is one of them, no AI is asked at all.
    known = starter_book.plan_tables(scanned)
    if known and len(known) == len(scanned["tables"]):
        return scanned, {"tables": [known[t["id"]] for t in scanned["tables"]],
                         "ai": False, "reason": "", "workbook": True}
    plan = doc_ai.plan(scanned, filename, use_ai=use_ai)
    if known:
        plan["tables"] = [known.get(p["id"], p) for p in plan["tables"]]
        plan["workbook"] = True
    return scanned, plan


# Lines of the AI-BOS workbook already in the books, per business, so the same
# workbook can be added to and uploaded again without a line going in twice.
_WORKBOOK_KEYS_MAX = 40000


def _workbook_keys(db, ctx) -> list:
    got = memory.recall(db, ctx.tenant, "workbook_rows", ctx.business_id or "default") or {}
    return list(got.get("keys") or [])


def _remember_workbook_keys(db, ctx, keys: list) -> None:
    if not keys:
        return
    have = _workbook_keys(db, ctx)
    seen = set(have)
    merged = (have + [k for k in keys if k not in seen])[-_WORKBOOK_KEYS_MAX:]
    memory.remember(db, ctx.tenant, "workbook_rows", ctx.business_id or "default", {"keys": merged})


def _with_file_records(context: dict, scanned: dict, plan_by_id: dict) -> dict:
    """The context, plus the products and workers listed in this same workbook.

    A wage to a worker on the file's own Workers sheet is not a stranger: they
    are added before any wage is filed, so asking "Who is Chanda?" about a name
    two sheets over would only waste the owner's time."""
    extra = {"products": [], "employees": []}
    for t in scanned.get("tables", []):
        p = plan_by_id.get(t["id"]) or {}
        kind = p.get("workbook")
        if kind not in starter_book.RECORD_KINDS:
            continue
        have = context["products"] if kind == "products" else context["employees"]
        got = starter_book.records(kind, t, p.get("mapping") or {}, have)
        target = extra["products" if kind == "products" else "employees"]
        target.extend({"id": None, "name": r["name"]} for r in got["new"])
    if not extra["products"] and not extra["employees"]:
        return context
    return {**context, "products": context["products"] + extra["products"],
            "employees": context["employees"] + extra["employees"]}


def _add_workbook_records(db, ctx, scanned: dict, plan_by_id: dict, picked: dict) -> dict:
    """Put the workbook's new products and workers on file, before any line
    that mentions them is matched. Never fails the import."""
    made = {"employees": [], "products": [], "known": 0}
    for t in scanned.get("tables", []):
        p = plan_by_id.get(t["id"]) or {}
        kind = p.get("workbook")
        if kind not in starter_book.RECORD_KINDS or t["id"] not in picked:
            continue
        try:
            have = (products_api.list_products(db, ctx.tenant, business_id=ctx.business_id)
                    if kind == "products" else payroll_api.list_employees(db, ctx.tenant)) or []
        except Exception as exc:  # noqa: BLE001
            logger.info("workbook: could not read %s (%s)", kind, exc)
            continue
        got = starter_book.records(kind, t, p.get("mapping") or {}, have)
        made["known"] += len(got["known"])
        for rec in got["new"]:
            try:
                if kind == "products":
                    products_api.create_product(db, ctx.tenant, rec, business_id=ctx.business_id)
                    made["products"].append(rec["name"])
                else:
                    payroll_api.create_employee(db, ctx.tenant, rec)
                    made["employees"].append(rec["name"])
            except Exception as exc:  # noqa: BLE001 — one odd line never stops the rest
                logger.info("workbook: could not add %s %r (%s)", kind, rec.get("name"), exc)
    return made


# Columns that never say what a line was FOR. A cash book keeps the date, the
# payment channel and a running balance beside the description, and sweeping
# them into the text turned "franscis" into "june salary franscis 2026-07-11
# AIRTEL MONEY" — which matched no worker on the register and asked the owner a
# question with a date in the middle of the person's name.
_NOT_DESCRIPTIVE = ("date", "day", "via", "channel", "method", "balance", "bal",
                    "direction", "amount", "in", "out", "qty", "quantity", "unit",
                    "unit p", "no", "ref", "total", "rate", "price")


def _method_column(table: dict) -> str | None:
    """The column saying HOW the money moved ("VIA", "Paid by", "Channel")."""
    for c in table.get("columns", []):
        n = _norm_col(c)
        if n in ("via", "method", "channel", "paid by", "payment method", "mode",
                 "payment mode", "paid via", "through", "type of payment"):
            return c
    return None


def _note_columns(table: dict, mapping: dict) -> list:
    """Columns carrying the owner's own words about a line.

    A comment is often the only thing that makes a row mean anything: on this
    cash book "june salary" beside a name is the sole reason the line is a wage
    and not a transfer to a stranger."""
    out = []
    for c in table.get("columns", []):
        n = _norm_col(c)
        if n.startswith("comment") or n in ("note", "notes", "remark", "remarks",
                                            "details", "narration", "particulars",
                                            "memo", "purpose", "reason"):
            if c not in out:
                out.append(c)
    return out


def _heading(table: dict, mapping: dict) -> str:
    """What the table as a whole is about, for lines that do not say.

    A table with a quantity AND a unit price is an itemised purchase list, whatever
    its title says — that is what those two columns together mean. Without this,
    "boom cream 750ml" and "vatra 330ml" were things AI-BOS could not place,
    rather than obviously stock that was bought."""
    parts = [str(table.get("title") or ""), str(table.get("sheet") or "")]
    cols = " ".join(_norm_col(c) for c in table.get("columns", []))
    has_qty = bool(mapping.get("quantity")) or " qty" in f" {cols}" or "quantity" in cols
    has_price = any(w in cols for w in ("unit p", "unit price", "unitprice", "rate"))
    if has_qty and has_price:
        parts.append("stock purchase of goods")
    return " ".join(p for p in parts if p)


def _text_columns(table: dict, mapping: dict) -> list:
    """The columns whose words say what a row was for.

    The mapped description and counterparty lead, because they are what the
    owner pointed at. On an unpivoted matrix the member's name is a label
    column, which no header hint would ever find, so those come next — minus
    the ones that carry a date, a channel or a figure rather than a meaning."""
    cols = [c for c in (mapping.get("counterparty"), mapping.get("description")) if c]
    for c in table.get("label_columns", []):
        if c in cols or c.startswith("_") or _norm_col(c) in _NOT_DESCRIPTIVE:
            continue
        # A column of dates describes when, never what.
        vals = [r.get(c) for r in (table.get("rows") or [])[:40]]
        vals = [v for v in vals if v not in (None, "")]
        if vals and sum(1 for v in vals if sheetscan.is_date_like(v)) > len(vals) * 0.5:
            continue
        cols.append(c)
    # A comment column is worth reading even when it was not the mapped one:
    # on a cash book the name is in DESCRIPTION and the word "salary" only there.
    for c in table.get("columns", []):
        if c not in cols and _norm_col(c).startswith("comment"):
            cols.append(c)
    return cols[:4]


def _norm_col(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", str(name).lower()).strip()


@app.post("/documents/scan")
def documents_scan(
    file: UploadFile = File(...),
    use_ai: bool = Query(True),
    ctx: membership.Context = Depends(membership.require_write),
):
    """Read the WHOLE file: every sheet, every table on it, what each one is, and
    what AI-BOS needs the owner to tell it before importing."""
    db = _require_db()
    content = file.file.read()
    _enforce_upload_size(content)
    filename = file.filename or "upload.xlsx"

    scanned, plan = _scan_and_plan(content, filename, use_ai)
    base_context = _business_context(db, ctx)
    by_id = {p["id"]: p for p in plan["tables"]}
    workbook = bool(plan.get("workbook"))
    context = _with_file_records(base_context, scanned, by_id) if workbook else base_context
    known_keys = set(_workbook_keys(db, ctx)) if workbook else set()

    tables, questions = [], []
    for t in scanned["tables"]:
        p = by_id.get(t["id"], {})
        mapping = p.get("mapping", {})
        kind = p.get("workbook")
        out = {
            "id": t["id"], "sheet": t["sheet"], "title": t["title"],
            "header_row": t["header_row"], "orientation": t["orientation"],
            "columns": [c for c in t["columns"] if not c.startswith("_")],
            "row_count": t["row_count"], "nonzero_rows": t["nonzero_rows"],
            "total_rows": t["total_rows"], "notes": t["notes"],
            # Lines whose running balance disagrees with the figures on them.
            # Reported, never corrected: only the owner knows which is right.
            "balance_checks": (t.get("balance_checks") or [])[:50],
            "dropped_columns": t["dropped_columns"],
            "what_it_is": p.get("what_it_is", ""), "import": p.get("import", False),
            "reason": p.get("reason", ""), "event_type": p.get("event_type", "Expense"),
            "mapping": mapping, "confidence": p.get("confidence", 0.5),
            "rows": [{k: v for k, v in r.items() if not k.startswith("_")}
                     for r in t["rows"][:PREVIEW_ROWS_PER_TABLE]],
        }
        if kind:
            out["workbook"] = kind
        if kind in ("guide", "lists"):
            # Words, not figures: "looks like an unused template" is not news here.
            out["notes"] = []
        if kind in starter_book.RECORD_KINDS:
            # A list of products or workers: put on file, not booked as money.
            have = base_context["products" if kind == "products" else "employees"]
            got = starter_book.records(kind, t, mapping, have)
            out["records"] = {"new": [r["name"] for r in got["new"]][:30],
                              "new_count": len(got["new"]), "known_count": len(got["known"])}
            out["import"] = bool(got["new"])
            if not got["new"] and got["known"]:
                out["reason"] = "Everything on this sheet is already on your list."
        elif kind in starter_book.BY_KIND and p.get("import") and mapping.get("amount"):
            res = starter_book.resolve(kind, t, mapping, context, known_keys,
                                       starter_book.heading_for(kind))
            out["counts"] = res["counts"]
            out["already"] = res["already"]
            if res["already"] and res["already"] >= t["nonzero_rows"]:
                out["import"] = False
                out["reason"] = "Every line on this sheet is already in your books."
            for q in res["questions"]:
                questions.append({**q, "table": t["id"], "sheet": t["sheet"]})
        elif p.get("import") and mapping.get("amount"):
            res = attach.resolve_table(t["rows"], mapping, context, _text_columns(t, mapping),
                                       heading=_heading(t, mapping))
            out["counts"] = res["counts"]
            for q in res["questions"]:
                questions.append({**q, "table": t["id"], "sheet": t["sheet"]})
        tables.append(out)

    # One question per unknown thing across the whole file, biggest first: an
    # owner should be asked about Chanda once, not once for each month she was paid.
    merged: dict = {}
    for q in questions:
        key = f"{q['type']}::{attach._norm(q.get('name'))}"
        slot = merged.setdefault(key, {**q, "key": key, "tables": [], "count": 0,
                                       "lines": [], "total": 0.0, "sheets": []})
        slot["count"] += q.get("count", 1)
        slot["total"] = round(slot["total"] + float(q.get("total") or 0), 2)
        for ln in (q.get("lines") or []):
            if len(slot["lines"]) < 8:
                slot["lines"].append({**ln, "sheet": q.get("sheet")})
        if q.get("sheet") and q["sheet"] not in slot["sheets"]:
            slot["sheets"].append(q["sheet"])
        if q["table"] not in slot["tables"]:
            slot["tables"].append(q["table"])
    questions = sorted(merged.values(), key=lambda q: -q["count"])[:MAX_QUESTIONS]

    return {
        "ok": True,
        "filename": filename,
        "fingerprint": _import_fingerprint(content, None, ctx.business_id),
        "sheets": scanned["sheets"],
        "sheet_count": scanned["sheet_count"],
        "table_count": scanned["table_count"],
        "row_total": scanned["row_total"],
        "nonzero_total": scanned["nonzero_total"],
        "tables": tables,
        "questions": questions,
        "ai": plan.get("ai", False),
        "ai_note": plan.get("reason", ""),
        # The file is (or holds sheets from) the AI-BOS workbook.
        "workbook": workbook,
        "known": {"employees": len(base_context["employees"]),
                  "products": len(context["products"]),
                  "parties": len(context["parties"])},
        "event_types": list(nervous.EVENT_TYPES),
    }


@app.post("/documents/import")
def documents_import(
    file: UploadFile = File(...),
    tables: str = Form("[]"),          # [{id, event_type?, mapping?}] — the owner's choices
    answers: str = Form("{}"),         # {question key: {action, ...}}
    currency: str = Form("ZMW"),
    use_ai: bool = Form(True),
    force: bool = Form(False),
    ctx: membership.Context = Depends(membership.require_write),
):
    """Import every table the owner kept, each row filed against the worker,
    product or expense category it actually belongs to."""
    db = _require_db()
    try:
        chosen = json.loads(tables or "[]")
        answers_d = json.loads(answers or "{}")
        if not isinstance(chosen, list) or not isinstance(answers_d, dict):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="tables must be a JSON list and answers a JSON object.")

    content = file.file.read()
    _enforce_upload_size(content)
    filename = file.filename or "upload.xlsx"

    fingerprint = _import_fingerprint(content, None, ctx.business_id)
    before = memory.recall(db, ctx.tenant, "excel_import", fingerprint)
    if before and not force:
        raise HTTPException(status_code=409, detail={
            "code": "already_imported",
            "message": "This file has already been imported into these books. "
                       "Importing it again records every row a second time.",
            "imported_at": before.get("at"), "saved_count": before.get("saved"),
        })

    scanned, plan = _scan_and_plan(content, filename, use_ai)
    # Put any new workers and products on file FIRST, so every row that
    # mentions them matches a real record instead of only carrying a name.
    recorded = _record_from_answers(db, ctx, answers_d)
    planned = {p["id"]: p for p in plan["tables"]}
    picked = {c.get("id"): c for c in chosen if isinstance(c, dict) and c.get("id")}
    if not picked:
        picked = {p["id"]: {} for p in plan["tables"] if p.get("import")}
    if not picked:
        raise HTTPException(status_code=400, detail=(
            "There was nothing to import: every table in this file is either empty "
            "or holds totals worked out from another table."))
    # The AI-BOS workbook's Products and Workers sheets go on file before any
    # sale, purchase or wage that names them is matched.
    workbook = bool(plan.get("workbook"))
    wb_made = _add_workbook_records(db, ctx, scanned, planned, picked) if workbook else None
    if wb_made:
        recorded = {"employees": (recorded.get("employees") or []) + wb_made["employees"],
                    "products": (recorded.get("products") or []) + wb_made["products"]}
    context = _business_context(db, ctx)
    known_keys = set(_workbook_keys(db, ctx)) if workbook else set()

    events, skipped, per_table, new_workers, new_products = [], [], [], set(), set()
    event_keys: list = []          # each event's workbook line, kept once it is saved
    already = 0
    undated = 0                    # lines whose date could not be read: they wait for the owner

    for table in scanned["tables"]:
        if table["id"] not in picked:
            continue
        choice = picked[table["id"]]
        base = planned.get(table["id"], {})
        kind = base.get("workbook")
        if kind in starter_book.RECORD_KINDS or kind in ("guide", "lists"):
            continue
        # A workbook sheet is what its headings say it is, whatever was sent.
        mapping = (base.get("mapping") if kind else choice.get("mapping") or base.get("mapping")) or {}
        etype = (base.get("event_type") if kind else choice.get("event_type") or base.get("event_type")) or "Expense"
        if not mapping.get("amount"):
            skipped.append({"table": table["id"], "why": "No column in this table holds a money figure."})
            continue

        ctx_for_table = {**context, "default_type": etype}
        if kind in starter_book.BY_KIND:
            res = starter_book.resolve(kind, table, mapping, ctx_for_table, known_keys,
                                       starter_book.heading_for(kind))
            already += res["already"]
        else:
            res = attach.resolve_table(table["rows"], mapping, ctx_for_table,
                                       _text_columns(table, mapping),
                                       heading=_heading(table, mapping))
        rows = attach.apply_answers(res["rows"], answers_d)

        made = 0
        for row in rows:
            if row.get("_skip"):
                continue
            verdict = row.get("_resolved") or {}
            ev = _row_to_event(row, mapping, verdict, currency, table)
            if ev is None:
                continue
            try:
                nervous.validate(ev)
            except nervous.PipelineError as e:
                skipped.append({"table": table["id"], "row": row.get("_row"), "why": str(e)})
                continue
            events.append(ev)
            event_keys.append(row.get("_key"))
            made += 1
            if mapping.get("date") and ev.occurred_at is None:
                undated += 1
            extra = verdict.get("payload_extra") or {}
            if verdict.get("kind") == "wages" and not extra.get("employee_id") and extra.get("employee"):
                new_workers.add(extra["employee"])
            if verdict.get("kind") == "stock" and not extra.get("product_id") and extra.get("items"):
                new_products.add(str(extra["items"][0]))
        per_table.append({"table": table["id"], "sheet": table["sheet"],
                          "title": table["title"], "events": made,
                          "event_type": etype, "counts": res["counts"]})

    if not events:
        if wb_made and (wb_made["products"] or wb_made["employees"]):
            # Only the lists were filled in: putting them on file IS the import.
            return {"ok": True, "saved_count": 0, "errors": [], "error_count": 0,
                    "tables": per_table, "skipped": skipped[:100], "event_count": 0,
                    "workers_not_on_register": [], "products_not_on_list": [],
                    "recorded": recorded, "already": already}
        if already:
            raise HTTPException(status_code=400, detail=(
                "Every line in this workbook is already in your books from an earlier upload. "
                "Add new lines to it and upload it again."))
        raise HTTPException(status_code=400, detail=(
            "Nothing in the tables you chose could be imported. "
            + (skipped[0]["why"] if skipped else "Every row was blank, zero, or a total.")))

    result = nervous.ingest_batch(db, ctx.tenant, events, business_id=ctx.business_id,
                                  actor_role=ctx.role, actor_id=ctx.actor)
    result.pop("saved", None)
    failed = {e.get("index") for e in (result.get("errors") or []) if isinstance(e, dict)}
    result["errors"] = (result.get("errors") or [])[:200]
    result["error_count"] = len(result["errors"])

    if result.get("saved_count"):
        from datetime import datetime, timezone
        memory.remember(db, ctx.tenant, "excel_import", fingerprint, {
            "at": datetime.now(timezone.utc).isoformat(), "saved": result.get("saved_count"),
            "file": filename[:120], "rows": len(events)})
    if workbook:
        # Only lines that really went in, so a line that failed goes in next time.
        _remember_workbook_keys(db, ctx, [k for i, k in enumerate(event_keys)
                                          if k and i not in failed])

    return {
        "ok": True, **result,
        "tables": per_table,
        "skipped": skipped[:100],
        "event_count": len(events),
        # Named so the owner can add them properly afterwards, rather than
        # discovering later that a wage went in against nobody.
        "workers_not_on_register": sorted(new_workers)[:50],
        "products_not_on_list": sorted(new_products)[:50],
        # What the owner's answers (and the workbook's lists) put on file for good.
        "recorded": recorded,
        # Workbook lines left out because an earlier upload already brought them in.
        "already": already,
        # Lines under today's date because theirs could not be read, waiting for
        # the owner to put the right one.
        "undated": undated,
    }


def _row_to_event(row: dict, mapping: dict, verdict: dict, currency: str, table: dict):
    """One resolved row → an event, carrying what it was attached to."""
    amount = sheetscan.to_number(row.get(mapping.get("amount")))
    if amount is None or amount == 0:
        return None
    payload = {"currency": currency, "amount": abs(amount)}
    payload.update(verdict.get("payload_extra") or {})

    desc = row.get(mapping.get("description")) if mapping.get("description") else None
    cp = row.get(mapping.get("counterparty")) if mapping.get("counterparty") else None

    # How the money moved, kept on the event: the difference between "we spent
    # K6,032 on diesel" and "K6,032 left the Airtel float on the 23rd".
    method_col = _method_column(table)
    method = attach.payment_method_of(row.get(method_col)) if method_col else ""
    if method:
        payload["payment_method"] = method

    # The owner's own words, which are often the only thing that makes the line
    # mean anything. Kept whole on the note rather than thrown away after the
    # category was worked out from them.
    notes = []
    for col in _note_columns(table, mapping):
        v = row.get(col)
        if v not in (None, "") and str(v).strip() not in notes:
            notes.append(str(v).strip())
    note_parts = [str(x).strip() for x in (desc, cp) if x not in (None, "")]
    for n in notes:
        if n not in note_parts:
            note_parts.append(n)
    label = " — ".join(note_parts)
    payload["note"] = (label or f'{table["title"]} ({table["sheet"]})')[:300]
    payload["source_sheet"] = str(table.get("sheet"))[:60]
    if row.get("_row"):
        payload["source_row"] = row["_row"]

    # When it happened. A table with a date column and a line in it that gives
    # no readable date waits for the owner, instead of counting as today's.
    occurred = ingestion._parse_date(row.get(mapping.get("date"))) if mapping.get("date") else None
    undated = bool(mapping.get("date")) and occurred is None
    if undated:
        payload["note"] = ingestion.undated_note(row.get(mapping.get("date")), payload["note"])

    # A figure that was negative in its column is money coming back. Booked as an
    # ordinary receipt it would show as income the business never earned.
    # Decided HERE, once the note, the payment method and the source row are
    # already on the payload, so a reversal is as traceable as any other line —
    # returning earlier left the one refund in the file with no note, no sheet
    # and no row number to find it by.
    if row.get("_reversal"):
        payload["direction"] = ("from_supplier" if row.get("Direction") == "in"
                                else "to_customer")
        payload["note_reversal"] = True
        return nervous.EventIn(
            event_type="Refund", payload=payload, source="excel",
            occurred_at=occurred, confidence=ingestion.UNDATED_CONFIDENCE if undated else 0.7)

    etype = verdict.get("event_type") or "Expense"
    if cp not in (None, "") and not any(k in payload for k in ("customer", "supplier", "employee")):
        payload[ingestion._COUNTERPARTY_KEY.get(etype, "counterparty")] = str(cp)[:120]
    if etype == "Expense" and not payload.get("category"):
        payload["category"] = "general"

    return nervous.EventIn(
        event_type=etype,
        payload=payload,
        source="excel",
        occurred_at=occurred,
        # What AI-BOS worked out, not what a person confirmed: below the
        # auto-confirm line these stay pending until the owner looks at them.
        # A line of the AI-BOS workbook that nothing had to be worked out for
        # (the owner chose the sheet, the date, the amount and the category)
        # is the owner's own entry, booked like one typed on the Record page.
        confidence=ingestion.UNDATED_CONFIDENCE if undated else
        min(float(verdict.get("confidence") or 0.5), 0.99 if verdict.get("sure") else 0.98),
    )


@app.post("/ingest/qr")
def ingest_qr(req: QrRequest, user_id: str = Depends(require_user)):
    """Decoded QR string → a PROPOSED event (reviewed before saving, like classify)."""
    _require_db()
    proposal = ingestion.parse_qr(req.payload, req.currency)
    return {"ok": True, "proposal": proposal}


@app.post("/ingest/receipt")
def ingest_receipt(
    file: UploadFile = File(...),
    currency: str = Query("ZMW"),
    # A vision-model call per photo: throttled like classify and transcribe.
    user_id: str = Depends(rate_limit.limiter("receipt", 20, 60)),
):
    """Receipt photo/upload → vision-OCR → a PROPOSED Purchase (reviewed before saving)."""
    _require_db()
    try:
        content = file.file.read()
        _enforce_upload_size(content)
        proposal = ocr.parse_receipt_image(content, file.content_type or "image/jpeg", currency)
        return {"ok": True, "proposal": proposal}
    except HTTPException:
        raise                     # preserve 413 (too large) etc.
    except Exception as exc:  # noqa: BLE001
        logger.error("ingest_receipt error: %s\n%s", exc, traceback.format_exc())
        raise HTTPException(status_code=502, detail=f"Could not read the receipt: {type(exc).__name__}")


@app.get("/twin")
def get_twin(ctx: membership.Context = Depends(membership.require_context)):
    """
    The Digital Twin — current business state derived from confirmed events.
    Members read the tenant they belong to (staff/accountant see the owner's).
    `monthly` is shaped for the existing store/engines (RFC-001 §7 bridge).
    """
    db = _require_db()
    return {"ok": True, "twin": twin.get_state(db, ctx.tenant, ctx.business_id)}


@app.post("/twin/rebuild")
def rebuild_twin(ctx: membership.Context = Depends(membership.require_context)):
    """Force a full replay of the event log into the twin (idempotent recovery)."""
    db = _require_db()
    return {"ok": True, "twin": twin.rebuild(db, ctx.tenant, ctx.business_id)}


class TwinSeedRequest(BaseModel):
    opening_cash: Optional[float] = None
    currency: Optional[str] = None


@app.post("/twin/seed")
def seed_twin(req: TwinSeedRequest, ctx: membership.Context = Depends(membership.require_write)):
    """Seed the twin's opening cash + currency (Setup Wizard, Initiative 1).
    The opening balance moves the money figure, so it is the owner's alone."""
    if req.opening_cash is not None:
        _staff_may_not_touch_money(ctx)
    db = _require_db()
    return {"ok": True, "twin": twin.seed(db, ctx.tenant, req.opening_cash, req.currency, ctx.business_id)}


# Every stock movement, not the newest 1,000 events of any kind. On-hand is
# opening stock plus EVERY receipt, sale and adjustment ever confirmed; reading
# a capped slice of the whole log silently forgot a shop's older deliveries.
_STOCK_EVENT_TYPES = ("InventoryReceipt", "Sale", "InventoryAdjustment")


def _stock_events(db, ctx: "membership.Context") -> list:
    return nervous.list_events(db, ctx.tenant, status="confirmed", limit=200000,
                               business_id=ctx.business_id, event_types=_STOCK_EVENT_TYPES)


# ── Future hooks: engines, recommendations, simulation (Initiatives 10, 12) ───

@app.get("/engines")
def list_engines(user_id: str = Depends(require_user)):
    """The registered intelligence engines + which events each subscribes to."""
    return {"ok": True, "engines": engines_api.engine_catalog()}


@app.get("/recommendations")
def get_recommendations(ctx: membership.Context = Depends(membership.require_context)):
    """Run every engine against the Digital Twin → explainable recommendations
    (Bible 9th Law: each carries what/why/evidence/confidence/alternatives)."""
    db = _require_db()
    state = twin.get_state(db, ctx.tenant, ctx.business_id)
    # Build the engine context once: catalog + derived stock + low-stock list.
    prods = products_api.list_products(db, ctx.tenant, business_id=ctx.business_id)
    stock = products_api.compute_stock(prods, _stock_events(db, ctx) if prods else [])
    context = {"products": prods, "stock": stock, "low_stock": products_api.low_stock(prods, stock)}
    events = nervous.list_events(db, ctx.tenant, status="confirmed", limit=1000,
                                 business_id=ctx.business_id)
    recs = engines_api.run_all(state, events, context)
    # Ledger the batch (audit #20): annotates each rec with rec_id/status/
    # times_shown so the UI can take feedback. Best-effort pre-migration-0021.
    rec_store.record_shown(db, ctx.tenant, recs)
    return {"ok": True, "recommendations": recs, "count": len(recs)}


@app.post("/recommendations/{rec_id}/status")
def recommendation_feedback(rec_id: str, body: Dict[str, Any] = Body(...),
                                  ctx: membership.Context = Depends(membership.require_write)):
    """Owner feedback on advice: accepted ('did this') or dismissed."""
    db = _require_db()
    try:
        row = rec_store.set_status(db, ctx.tenant, rec_id, str(body.get("status") or ""))
        return {"ok": True, "recommendation": row}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/recommendations/track-record")
def recommendations_track_record(ctx: membership.Context = Depends(membership.require_context)):
    """AI-BOS's own advice scoreboard — self-auditing intelligence."""
    db = _require_db()
    return {"ok": True, **rec_store.track_record(db, ctx.tenant)}


# ── Products catalog (Initiative 3) ───────────────────────────────────────────

@app.get("/products")
def get_products(ctx: membership.Context = Depends(membership.require_context)):
    db = _require_db()
    prods = products_api.list_products(db, ctx.tenant, business_id=ctx.business_id)
    stock = products_api.compute_stock(prods, _stock_events(db, ctx) if prods else [])
    # Attach derived on-hand so the catalog can show stock without a second call.
    for p in prods:
        p["on_hand"] = stock.get(products_api.normalize_name(p.get("name")), 0)
    return {"ok": True, "products": prods}


@app.post("/products")
def create_product(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    try:
        return {"ok": True, "product": products_api.create_product(db, ctx.tenant, body, business_id=ctx.business_id)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/products/stock-take")
def stock_take(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    """Guided stock count (audit #49): the owner enters the ACTUAL on-hand for
    each product; AI-BOS posts one InventoryAdjustment per discrepancy (delta =
    counted − current), through the spine like every other event. Nothing is
    adjusted where the count matches."""
    db = _require_db()
    counts = body.get("counts") or []
    if not isinstance(counts, list) or not counts:
        raise HTTPException(status_code=400, detail="Provide counts: [{name, counted}].")

    prods = products_api.list_products(db, ctx.tenant, business_id=ctx.business_id)
    stock = products_api.compute_stock(prods, _stock_events(db, ctx))

    adjusted, skipped = 0, 0
    for c in counts:
        name = str(c.get("name") or "").strip()
        if not name or c.get("counted") in (None, ""):
            skipped += 1
            continue
        try:
            counted = float(c["counted"])
        except (TypeError, ValueError):
            skipped += 1
            continue
        current = stock.get(products_api.normalize_name(name), 0.0)
        delta = round(counted - current, 4)
        if abs(delta) < 0.0001:
            continue                                   # count matches — no event
        nervous.ingest(db, ctx.tenant, nervous.EventIn(
            event_type="InventoryAdjustment",
            payload={"item": name, "delta_qty": delta,
                     "note": f"Stock-take: counted {counted:g}, system had {current:g}"},
            source="manual", status="confirmed",
        ), actor_role=ctx.role, actor_id=ctx.actor, business_id=ctx.business_id)
        adjusted += 1
    return {"ok": True, "adjusted": adjusted, "skipped": skipped}


@app.post("/products/import/loyverse")
def import_loyverse_items(file: UploadFile = File(...), ctx: membership.Context = Depends(membership.require_write)):
    """Loyverse items export → the product catalog in one upload (audit #29).
    Idempotent by product name: re-importing refreshes nothing and duplicates
    nothing — existing names are skipped."""
    db = _require_db()
    content = file.file.read()
    _enforce_upload_size(content)
    try:
        parsed = loyverse.parse_items_csv(content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    existing = {products_api.normalize_name(p.get("name"))
                for p in products_api.list_products(db, ctx.tenant, business_id=ctx.business_id)}
    created, skipped_existing = [], 0
    for body in parsed["products"]:
        if products_api.normalize_name(body["name"]) in existing:
            skipped_existing += 1
            continue
        try:
            created.append(products_api.create_product(db, ctx.tenant, body, business_id=ctx.business_id))
        except ValueError as e:
            parsed["skipped"].append(f"{body['name']}: {e}")
    return {"ok": True, "store": parsed["store"], "created_count": len(created),
            "skipped_existing": skipped_existing, "warnings": parsed["skipped"][:20]}


@app.patch("/products/{product_id}")
def patch_product(product_id: str, body: Dict[str, Any] = Body(...),
                        ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    try:
        return {"ok": True, "product": products_api.update_product(db, ctx.tenant, product_id, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/products/{product_id}")
def remove_product(product_id: str, ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    products_api.delete_product(db, ctx.tenant, product_id)
    return {"ok": True}


# ── Statutory compliance calendar (audit #25) ─────────────────────────────────

@app.post("/schedule/statutory")
def seed_statutory_calendar(ctx: membership.Context = Depends(membership.require_write)):
    """One tap: recurring PAYE/NAPSA/NHIMA reminders on the 10th, pre-filled
    from the latest payroll run. Idempotent by title. Recurrence is the paid
    Scheduler layer — same gate."""
    entitlements.require_feature(ctx.tenant, "schedule")
    db = _require_db()
    created, candidates = _seed_statutory(db, ctx.tenant, ctx.business_id)
    return {"ok": True, "created": created, "created_count": len(created),
            "skipped_existing": len(candidates) - len(created)}


def _seed_statutory(db, tenant: str, business_id: Optional[str]) -> tuple[list, list]:
    """The PAYE, NAPSA, NHIMA (and levy) reminders on the 10th that are not on
    the Schedule yet, made, amounts from the latest payroll run."""
    runs = payroll_api.list_runs(db, tenant, limit=1)
    totals = (runs[0].get("totals") if runs else None) or None
    candidates = compliance_api.statutory_items(totals)
    existing = schedule_api.list_items(db, tenant, horizon_days=60, business_id=business_id)
    created = [schedule_api.create_item(db, tenant, item, business_id=business_id)
               for item in compliance_api.missing_items(
                   [r.get("title") for r in existing], candidates)]
    return created, candidates


def _reminders_with_first_run(db, ctx: membership.Context) -> list:
    """The first payroll run sets the statutory reminders by itself.

    "Never miss ZRA, NAPSA or NHIMA again" was a button on the Schedule page,
    so the owner who needed it most, the one running payroll for the first
    time, had to find it first. Only the FIRST run does this: an owner who has
    run payroll before and took a reminder off meant it. Never costs the run."""
    try:
        if not entitlements.can_access(entitlements.user_tier(ctx.tenant), "schedule"):
            return []
        if len(payroll_api.list_runs(db, ctx.tenant, limit=2)) != 1:
            return []
        created, _ = _seed_statutory(db, ctx.tenant, ctx.business_id)
        return [c.get("title") for c in created if c]
    except Exception as e:  # noqa: BLE001 — the run is already made and must stand
        log.warning("[payroll] statutory reminders not set for %s: %s", ctx.tenant, e)
        return []


# ── Parties: customers & suppliers (audit #6) ─────────────────────────────────
# CRUD is free, like recording — parties are how AI-BOS learns who the business
# deals with. The paid layer is the intelligence computed OVER them (engine2).

@app.get("/members/me")
def my_membership(ctx: membership.Context = Depends(membership.require_context)):
    """The caller's own role + tenant — the frontend gates nav on this — and
    every set of books they can open, for the workspace switcher."""
    return {"ok": True, "role": ctx.role, "tenant": ctx.tenant, "is_owner": ctx.is_owner,
            "workspaces": membership.workspaces(get_db(), ctx.actor, ctx)}


@app.post("/members/accept")
def accept_memberships(ctx_user: str = Depends(require_user)):
    """On login: bind any pending invites for the caller's email to this
    account and activate them. Only an address the auth server says this
    account has PROVEN is used, never profiles.email (which the user can edit)
    and never the request body. See membership.verified_emails."""
    db = _require_db()
    emails = membership.verified_emails(db, ctx_user)
    activated = membership.accept_pending(db, ctx_user, emails) if emails else 0
    return {"ok": True, "activated": activated}


@app.get("/members")
def list_members(ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    return {"ok": True, "members": membership.list_members(db, ctx.tenant)}


@app.post("/members")
def invite_member(body: Dict[str, Any] = Body(...),
                        ctx: membership.Context = Depends(membership.require_owner)):
    # Inviting is Pro ('team'). Listing, changing and removing people stays
    # open, so an owner on Free can always take someone's access away.
    entitlements.require_feature(ctx.tenant, "team")
    db = _require_db()
    try:
        member = membership.invite_member(db, ctx.tenant, body.get("email"),
                                          body.get("role"), invited_by=ctx.actor)
        return {"ok": True, "member": member}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/members/{member_row_id}")
def patch_member(member_row_id: str, body: Dict[str, Any] = Body(...),
                       ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    try:
        return {"ok": True, "member": membership.update_member(db, ctx.tenant, member_row_id, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/members/{member_row_id}")
def revoke_member(member_row_id: str,
                        ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    membership.revoke_member(db, ctx.tenant, member_row_id)
    return {"ok": True}


# ── What AI-BOS has learned (audit #57) ────────────────────────────────────────

@app.get("/memory/summary")
def memory_summary(ctx: membership.Context = Depends(membership.require_context)):
    """The corrections-learning loop, made visible: how many supplier/customer
    aliases and category rules AI-BOS has picked up (Bible 8th Law: nothing
    entered twice)."""
    db = _require_db()
    return {"ok": True, **memory.summary(db, ctx.tenant)}


@app.get("/memory/mappings")
def memory_mappings(ctx: membership.Context = Depends(membership.require_context)):
    """Every learned mapping, so the owner can review and correct them (audit #57)."""
    db = _require_db()
    return {"ok": True, "mappings": memory.list_mappings(db, ctx.tenant)}


@app.delete("/memory/mappings/{mapping_id}")
def forget_mapping(mapping_id: str, ctx: membership.Context = Depends(membership.require_write)):
    """Owner corrects AI-BOS by deleting a wrong mapping (audit #57)."""
    db = _require_db()
    memory.forget(db, ctx.tenant, mapping_id)
    return {"ok": True}


# ── Export pack (audit #27/#28; Excel and "Export everything", 2 Jan 2027) ────
# The owner or the accountant may pull the open business's books out. CSV is for
# accounting software; Excel is for a person, with every date showing
# (exports.py says why the CSV's did not). "Everything" is the owner's alone.

_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _attachment(content, media: str, filename: str) -> Response:
    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": f"attachment; filename={filename}", "Cache-Control": "no-store"})


@app.get("/export/events.csv")
def export_events(ctx: membership.Context = Depends(membership.require_books)):
    events = nervous.list_events(_require_db(), ctx.tenant, limit=100000, business_id=ctx.business_id)
    return _attachment(exports_api.events_csv(events), "text/csv", "aibos_events.csv")


@app.get("/export/events.xlsx")
def export_events_excel(ctx: membership.Context = Depends(membership.require_books)):
    events = nervous.list_events(_require_db(), ctx.tenant, limit=100000, business_id=ctx.business_id)
    return _attachment(exports_api.events_xlsx(events), _XLSX, "aibos_events.xlsx")


@app.get("/export/pnl.csv")
def export_pnl(ctx: membership.Context = Depends(membership.require_books)):
    state = twin.get_state(_require_db(), ctx.tenant, ctx.business_id)
    return _attachment(exports_api.pnl_csv(state.get("monthly", [])), "text/csv", "aibos_pnl.csv")


@app.get("/export/pnl.xlsx")
def export_pnl_excel(ctx: membership.Context = Depends(membership.require_books)):
    state = twin.get_state(_require_db(), ctx.tenant, ctx.business_id)
    return _attachment(exports_api.pnl_xlsx(state.get("monthly", [])), _XLSX, "aibos_pnl.xlsx")


@app.post("/export/everything")
def export_everything(ctx: membership.Context = Depends(membership.require_owner),
                      _: str = Depends(rate_limit.limiter("export_all", 10, 3600))):
    """Start building the owner's whole record as one ZIP (full_export.py).
    On every plan, as the privacy page promises: no feature gate here."""
    _require_db()
    # Uploads that only this process holds, because storage was down when they came.
    held = {cid: entry for cid, entry in list(CABINET.items()) if entry.get("user_id") == ctx.tenant}
    return {"ok": True, "export": full_export.start(get_db, ctx.tenant, held)}


@app.get("/export/everything")
def export_everything_status(ctx: membership.Context = Depends(membership.require_owner)):
    return {"ok": True, "export": full_export.status(ctx.tenant)}


@app.get("/export/everything/{export_id}/file")
def export_everything_file(export_id: str, ctx: membership.Context = Depends(membership.require_owner)):
    job = full_export.finished(ctx.tenant, export_id)
    if job is None:
        raise HTTPException(status_code=404, detail="That export is no longer here. Please make it again.")
    return FileResponse(job.path, media_type="application/zip", filename=job.filename,
                        headers={"Cache-Control": "no-store"})


# ── Budgets & targets (audit #37) ─────────────────────────────────────────────
# Actuals vs the owner's PLAN. Targets are stored; actuals derive from the twin.

_BUDGETS_SETUP = ("Budgets are not set up on this database yet. "
                  "Run migration 0024_budgets.sql (or 0033, which includes it) in Supabase.")


@app.get("/budgets")
def get_budgets(month: str = Query(...), tz: int = Query(0, ge=-840, le=840),
                ctx: membership.Context = Depends(membership.require_context)):
    db = _require_db()
    try:
        rows = budgets_api.list_budgets(db, ctx.tenant, month=month, business_id=ctx.business_id)
    except Exception as e:  # noqa: BLE001
        from db import missing_schema
        if missing_schema(e, "budgets"):
            raise HTTPException(status_code=503, detail=_BUDGETS_SETUP)
        raise
    state = twin.get_state(db, ctx.tenant, ctx.business_id)
    var = budgets_api.variance(state.get("monthly", []), rows, month)
    # The month still running is judged on pace, not on half a month's actuals.
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    now = _dt.now(_tz.utc) + _td(minutes=tz)
    if var["lines"] and month == now.strftime("%Y-%m"):
        try:
            biz = twin._books_for(db, ctx.tenant, ctx.business_id)
            evs = nervous.list_events(db, ctx.tenant, status="confirmed", limit=200000, business_id=biz,
                                      event_types=("Sale",) + outlook_api.COST_TYPES)
            ol = outlook_api.outlook(state.get("monthly") or [], today=now.isoformat(),
                                     daily=outlook_api.daily_sales(evs), daily_cost=outlook_api.daily_costs(evs))
            if ol.get("ok"):
                var = budgets_api.pace(var, ol.get("this_month"))
        except Exception as e:  # noqa: BLE001 — the plan against actual stands without the pace
            logger.info("[budgets] pace skipped for %s: %s", ctx.tenant, e)
    return {"ok": True, "budgets": rows, **var}


@app.post("/budgets")
def set_budget(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    try:
        row = budgets_api.set_budget(db, ctx.tenant, str(body.get("month") or ""),
                                     str(body.get("metric") or ""), body.get("target"),
                                     business_id=ctx.business_id)
        return {"ok": True, "budget": row}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        from db import missing_schema
        if missing_schema(e, "budgets"):
            raise HTTPException(status_code=503, detail=_BUDGETS_SETUP)
        raise


@app.delete("/budgets/{budget_id}")
def remove_budget(budget_id: str, ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    budgets_api.delete_budget(db, ctx.tenant, budget_id, business_id=ctx.business_id)
    return {"ok": True}


# ── Teach AI-BOS your business: the owner interview (migration 0041) ───────────
# One question at a time. The AI chat reads the answers on every question, the
# money goals become monthly targets when the owner says so, and the AI-BOS
# workbook is made from them (interview.py, starter_book.py).

_INTERVIEW_SETUP = ("The interview is not set up on this database yet. "
                    "Run migration 0041_business_interviews.sql in Supabase.")


def _interview_row(db, ctx) -> dict:
    try:
        return interview_api.load(db, ctx.tenant, ctx.business_id)
    except Exception as e:  # noqa: BLE001
        if missing_schema(e, "business_interviews"):
            raise HTTPException(status_code=503, detail=_INTERVIEW_SETUP)
        raise


def _interview_state(row: dict, facts: dict, said: Optional[str] = None) -> dict:
    answers = (row or {}).get("answers") or {}
    industry = facts.get("industry")
    nxt = interview_api.next_question(answers, industry)
    return {
        "ok": True,
        "business": facts.get("name"), "industry": industry,
        "currency": facts.get("currency"), "symbol": interview_api.symbol_for(facts.get("currency")),
        "chapters": list(interview_api.CHAPTERS),
        "questions": [interview_api.phrase(q, facts.get("name"))
                      for q in interview_api.applicable(answers, industry)],
        "answers": answers,
        "next": nxt["id"] if nxt else None,
        "progress": interview_api.progress(answers, industry),
        "finished_at": (row or {}).get("finished_at"),
        "plan_applied_at": (row or {}).get("plan_applied_at"),
        # One line back about the answer just given, so the owner sees what
        # AI-BOS took from it.
        "said": said,
    }


@app.get("/interview")
def get_interview(ctx: membership.Context = Depends(membership.require_context)):
    db = _require_db()
    row = _interview_row(db, ctx)
    return _interview_state(row, interview_api.business_facts(db, ctx.tenant, ctx.business_id))


@app.post("/interview/answer")
def answer_interview(body: Dict[str, Any] = Body(...),
                     ctx: membership.Context = Depends(membership.require_owner)):
    """Save, skip or clear one answer: {id, value} | {id, skip: true} | {id, clear: true}."""
    db = _require_db()
    business_id = ctx.business_id or businesses_api.ensure_default_business(db, ctx.tenant)
    if not business_id:
        raise HTTPException(status_code=503, detail="Your business is not set up yet. Try again in a minute.")
    row = _interview_row(db, ctx)
    facts = interview_api.business_facts(db, ctx.tenant, business_id)
    qid = str(body.get("id") or "")
    skip, clear = bool(body.get("skip")), bool(body.get("clear"))
    try:
        answers = interview_api.record(row.get("answers") or {}, qid, body.get("value"),
                                       skip=skip, clear=clear)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finished = interview_api.progress(answers, facts["industry"])["finished"]
    try:
        saved = interview_api.save(db, ctx.tenant, business_id, answers, finished, existing=row)
    except Exception as e:  # noqa: BLE001
        if missing_schema(e, "business_interviews"):
            raise HTTPException(status_code=503, detail=_INTERVIEW_SETUP)
        raise
    said = None if (skip or clear) else interview_api.reflect(
        qid, answers, interview_api.symbol_for(facts["currency"]))
    return _interview_state(saved, facts, said)


def _interview_goal_plan(db, ctx, answers: dict) -> dict:
    """The goals as monthly targets, climbing from where the books say the
    business is (the last three whole months recorded) when there are any."""
    from datetime import date as _date
    start_sales = start_profit = None
    try:
        this_month = _date.today().strftime("%Y-%m")
        state = twin.get_state(db, ctx.tenant, ctx.business_id)
        done = sorted((m for m in (state.get("monthly") or [])
                       if m.get("month") and m["month"] < this_month), key=lambda m: m["month"])[-3:]
        if len(done) >= 2:
            rev = [float(m.get("revenue") or 0) for m in done]
            cost = [float(m.get("costs") or 0) for m in done]
            if sum(rev) > 0:
                start_sales = sum(rev) / len(rev)
                start_profit = max((sum(rev) - sum(cost)) / len(rev), 0.0)
    except Exception as e:  # noqa: BLE001 — the owner's own normal month stands in
        logger.info("[interview] books unavailable for the plan (%s): %s", ctx.tenant, e)
    return interview_api.goal_plan(answers, start_sales, start_profit)


def _plan_existing_budgets(db, ctx, plan: dict) -> list:
    try:
        rows = budgets_api.list_budgets(db, ctx.tenant, business_id=ctx.business_id)
    except Exception as e:  # noqa: BLE001
        if missing_schema(e, "budgets"):
            raise HTTPException(status_code=503, detail=_BUDGETS_SETUP)
        raise
    months = {m["month"] for m in plan.get("months") or []}
    return [b for b in rows if b.get("month") in months]


@app.get("/interview/plan")
def get_interview_plan(ctx: membership.Context = Depends(membership.require_context)):
    """What the goals would set as monthly targets, before anything is written."""
    db = _require_db()
    row = _interview_row(db, ctx)
    plan = _interview_goal_plan(db, ctx, row.get("answers") or {})
    if plan.get("ok"):
        write, kept = interview_api.plan_budget_rows(plan, _plan_existing_budgets(db, ctx, plan))
        plan["to_write"] = len(write)
        plan["kept"] = kept
        # Of those, the ones the owner set by hand (the rest this plan wrote).
        plan["own"] = interview_api.own_targets(kept)
    plan["applied_at"] = row.get("plan_applied_at")
    return {**plan, "ok": bool(plan.get("ok"))}


@app.post("/interview/plan")
def apply_interview_plan(ctx: membership.Context = Depends(membership.require_owner)):
    """Write the goals as monthly targets. A target the owner already set for a
    month is kept exactly as it is."""
    db = _require_db()
    row = _interview_row(db, ctx)
    plan = _interview_goal_plan(db, ctx, row.get("answers") or {})
    if not plan.get("ok"):
        raise HTTPException(status_code=400, detail=plan.get("reason") or "There are no goals to plan from yet.")
    write, kept = interview_api.plan_budget_rows(plan, _plan_existing_budgets(db, ctx, plan))
    written = 0
    for b in write:
        try:
            budgets_api.set_budget(db, ctx.tenant, b["month"], b["metric"], b["target"],
                                   business_id=ctx.business_id)
            written += 1
        except Exception as e:  # noqa: BLE001 — one month never stops the rest
            logger.info("[interview] target %s %s not written: %s", b["month"], b["metric"], e)
    if row:
        facts = interview_api.business_facts(db, ctx.tenant, ctx.business_id)
        answers = row.get("answers") or {}
        try:
            interview_api.save(db, ctx.tenant, row.get("business_id") or ctx.business_id, answers,
                               interview_api.progress(answers, facts["industry"])["finished"],
                               existing=row, plan_applied=True)
        except Exception as e:  # noqa: BLE001 — the targets are in; the date is a nicety
            logger.info("[interview] plan date not kept for %s: %s", ctx.tenant, e)
    return {"ok": True, "written": written, "kept": interview_api.own_targets(kept),
            "first_month": (plan.get("months") or [{}])[0].get("month")}


@app.get("/templates/workbook.xlsx")
def download_workbook(ctx: membership.Context = Depends(membership.require_write)):
    """The AI-BOS workbook, made for this business: its products and workers in
    the dropdowns, its own ways of being paid and biggest costs first."""
    db = _require_db()
    facts = interview_api.business_facts(db, ctx.tenant, ctx.business_id)
    try:
        answers = (interview_api.load(db, ctx.tenant, ctx.business_id) or {}).get("answers") or {}
    except Exception:  # noqa: BLE001 — the workbook works without the interview
        answers = {}

    def safe(fn, *a, **kw):
        try:
            return fn(*a, **kw) or []
        except Exception as exc:  # noqa: BLE001
            logger.info("workbook: %s unavailable (%s)", getattr(fn, "__name__", fn), exc)
            return []
    products = safe(products_api.list_products, db, ctx.tenant, business_id=ctx.business_id)
    workers = [e for e in safe(payroll_api.list_employees, db, ctx.tenant)
               if (e.get("status") or "active") == "active"]
    content = starter_book.build(facts["name"], facts["industry"], answers, products, workers)
    stem = re.sub(r"[^A-Za-z0-9 \-]+", "", facts["name"] or "").strip()[:60]
    filename = f"{stem} AI-BOS workbook.xlsx" if stem else starter_book.FILENAME
    return Response(content=content,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


# ── Businesses: portfolios under one login (audit #16) ────────────────────────
# The first business is free (backfilled for every account). Creating a SECOND
# is the Growth capability — so a portfolio owner sees separate books per venture.

@app.get("/businesses")
def get_businesses(ctx: membership.Context = Depends(membership.require_context)):
    db = _require_db()
    return {"ok": True, "businesses": businesses_api.list_businesses(db, ctx.tenant),
            "active": ctx.business_id}


@app.post("/businesses")
def create_business(body: Dict[str, Any] = Body(...),
                          ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    existing = businesses_api.list_businesses(db, ctx.tenant)
    if len(existing) >= 1:                            # 2nd+ business = Growth
        entitlements.require_feature(ctx.tenant, "multi_business")
    try:
        return {"ok": True, "business": businesses_api.create_business(db, ctx.tenant, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/businesses/{business_id}")
def patch_business(business_id: str, body: Dict[str, Any] = Body(...),
                         ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    try:
        return {"ok": True, "business": businesses_api.update_business(db, ctx.tenant, business_id, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/businesses/{business_id}/default")
def set_default_business(business_id: str,
                               ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    try:
        businesses_api.set_default(db, ctx.tenant, business_id)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/parties")
def get_parties(kind: Optional[str] = Query(None),
                      ctx: membership.Context = Depends(membership.require_context)):
    db = _require_db()
    rows = parties_api.list_parties(db, ctx.tenant, kind=kind, business_id=ctx.business_id)
    # Phrases saved as contacts before the name check are hidden, not deleted
    # (UI/UX audit 2026-10 A24): their entries stay in the books untouched.
    rows = [r for r in rows if parties_api.looks_like_name(r.get("name"))]
    if rows:
        # Every confirmed entry, not the newest 2,000 of any status: a
        # contact's totals are money, and money counts what is confirmed.
        events = nervous.list_events(db, ctx.tenant, status="confirmed", limit=200000,
                                     business_id=ctx.business_id)
        stats = parties_api.party_stats(events)
        for r in rows:
            r["stats"] = stats.get(r.get("normalized_key"), None)
    return {"ok": True, "parties": rows}


@app.post("/parties")
def create_party(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    try:
        # With its business: a party saved without one was invisible in the
        # list the owner had just added it to.
        return {"ok": True, "party": parties_api.create_party(db, ctx.tenant, body,
                                                              business_id=ctx.business_id)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/parties/{party_id}")
def patch_party(party_id: str, body: Dict[str, Any] = Body(...),
                      ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    try:
        return {"ok": True, "party": parties_api.update_party(db, ctx.tenant, party_id, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/parties/{party_id}")
def remove_party(party_id: str, ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    parties_api.delete_party(db, ctx.tenant, party_id)
    return {"ok": True}


@app.post("/parties/{keep_id}/merge/{remove_id}")
def merge_parties(keep_id: str, remove_id: str,
                        ctx: membership.Context = Depends(membership.require_write)):
    """Merge two duplicate parties (audit #6): keep one, fold the other in.
    Records an alias (removed name → kept name) in Business Memory so future
    recordings resolve to the survivor, then deletes the duplicate."""
    db = _require_db()
    rows = parties_api.list_parties(db, ctx.tenant, business_id=ctx.business_id)
    keep = next((p for p in rows if p.get("id") == keep_id), None)
    drop = next((p for p in rows if p.get("id") == remove_id), None)
    if not keep or not drop:
        raise HTTPException(status_code=404, detail="One or both parties not found.")
    if keep_id == remove_id:
        raise HTTPException(status_code=400, detail="Cannot merge a party into itself.")
    memory.remember(db, ctx.tenant, "alias", drop.get("normalized_key"),
                    {"name": keep.get("name")})
    parties_api.delete_party(db, ctx.tenant, remove_id)
    return {"ok": True, "kept": keep.get("name"), "merged": drop.get("name")}


@app.post("/parties/backfill")
def backfill_parties(ctx: membership.Context = Depends(membership.require_owner)):
    """Create parties from every existing event — idempotent, run-once bridge
    for accounts that recorded history before migration 0018."""
    db = _require_db()
    events = nervous.list_events(db, ctx.tenant, limit=100000)
    try:
        return {"ok": True, **parties_api.backfill(db, ctx.tenant, events)}
    except Exception as exc:  # noqa: BLE001 — most likely: migration 0018 not run
        logger.error("parties backfill error: %s", exc)
        raise HTTPException(status_code=500,
                            detail="Backfill failed — has migration 0018 been run?")


# ── WhatsApp recording bot (audit #11) — ready-for-keys ──────────────────────
# No user auth: Meta calls these. GET is the subscribe handshake (verify
# token); POST is HMAC-gated (deny-by-default without WHATSAPP_APP_SECRET).

@app.get("/whatsapp/webhook")
def whatsapp_verify(request: Request):
    challenge = whatsapp_bot.verify_challenge(dict(request.query_params))
    if challenge is None:
        raise HTTPException(status_code=403, detail="Verification failed.")
    return Response(content=challenge, media_type="text/plain")


@app.post("/whatsapp/webhook")
async def whatsapp_webhook(request: Request):
    body = await request.body()
    if not whatsapp_bot.valid_signature(
        os.environ.get("WHATSAPP_APP_SECRET"), body,
        request.headers.get("X-Hub-Signature-256"),
    ):
        raise HTTPException(status_code=403, detail="Bad signature.")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {"ok": True}                        # 200 — never make Meta retry junk
    db = get_db()
    if db is None:
        return {"ok": True, "skipped": "no database configured"}
    client = llm.client()
    # The model call and the database writes block; run them off the event loop
    # so one WhatsApp delivery does not stall every other request.
    from starlette.concurrency import run_in_threadpool
    result = await run_in_threadpool(whatsapp_bot.process_webhook, db, payload, client)
    return {"ok": True, **result}


# ── Invoices: the get-paid loop (audit #7) ────────────────────────────────────
# Send posts a confirmed credit Sale (+receivables); mark-paid posts the
# CustomerPayment. Since 22 Oct 2026 creating, sending and minting a pay link
# are Pro ('invoices'). Reading, editing, settling and cancelling stay open on
# every plan, so an owner who drops to Free never has money owed trapped.

@app.get("/invoices")
def get_invoices(status: Optional[str] = Query(None),
                       ctx: membership.Context = Depends(membership.require_context)):
    db = _require_db()
    return {"ok": True, "invoices": invoices_api.list_invoices(db, ctx.tenant, status=status, business_id=ctx.business_id)}


@app.post("/invoices")
def create_invoice(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    entitlements.require_feature(ctx.tenant, "invoices")
    db = _require_db()
    try:
        return {"ok": True, "invoice": invoices_api.create_invoice(db, ctx.tenant, body, business_id=ctx.business_id)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/invoices/{invoice_id}")
def patch_invoice(invoice_id: str, body: Dict[str, Any] = Body(...),
                        ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    try:
        return {"ok": True, "invoice": invoices_api.update_invoice(db, ctx.tenant, invoice_id, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/invoices/{invoice_id}")
def remove_invoice(invoice_id: str, ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    try:
        invoices_api.delete_invoice(db, ctx.tenant, invoice_id)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/invoices/{invoice_id}/send")
def send_invoice(invoice_id: str, ctx: membership.Context = Depends(membership.require_write)):
    entitlements.require_feature(ctx.tenant, "invoices")
    db = _require_db()
    try:
        return {"ok": True, "invoice": invoices_api.send_invoice(db, ctx.tenant, invoice_id)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# Money a person says has changed hands is the owner's to put in the books as
# final. A staff member's ordinary entries already wait for the owner (the
# spine makes them pending); these routes posted CONFIRMED money directly, so a
# cashier could mark an invoice paid and keep the cash, and the books agreed.
STAFF_MONEY_NOTE = ("Only the owner can record money as received, paid back or cancelled. "
                    "Record it on the Record page, where the owner confirms it.")

# Booking fields that change what a stay earns or what was paid for it.
BOOKING_MONEY_FIELDS = ("total_amount", "payment_status", "deposit_amount", "kept_amount",
                        "currency", "payment_method", "pay_request")


def _staff_may_not_touch_money(ctx: membership.Context, body: Optional[Dict[str, Any]] = None) -> None:
    """403 for anyone but the owner when `body` (or, with no body, the action
    itself) changes money that has been received, kept or cancelled."""
    if ctx.is_owner:
        return
    if body is None:
        raise HTTPException(status_code=403, detail=STAFF_MONEY_NOTE)
    touched = [k for k in BOOKING_MONEY_FIELDS if k in body]
    if str(body.get("payment_status") or "unpaid") == "unpaid" and touched == ["payment_status"]:
        return                                  # "not paid yet" moves no money
    if touched or str(body.get("status") or "") in ("cancelled", "no_show"):
        raise HTTPException(status_code=403, detail=STAFF_MONEY_NOTE)


@app.post("/invoices/{invoice_id}/mark-paid")
def mark_invoice_paid(invoice_id: str, body: Optional[Dict[str, Any]] = Body(None),
                      ctx: membership.Context = Depends(membership.require_write)):
    """The owner saw the money arrive some other way. `payment_method` says how
    (cash, mobile_money, bank or card), so it lands where it sits on the Money
    page; an older app that sends nothing still settles the invoice."""
    _staff_may_not_touch_money(ctx)
    db = _require_db()
    paid_by = (body or {}).get("payment_method")
    try:
        return {"ok": True, "invoice": invoices_api.mark_paid(
            db, ctx.tenant, invoice_id, paid_by=twin.method_key(paid_by) if paid_by else None)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/invoices/{invoice_id}/cancel")
def cancel_invoice(invoice_id: str, ctx: membership.Context = Depends(membership.require_write)):
    _staff_may_not_touch_money(ctx)
    db = _require_db()
    try:
        return {"ok": True, "invoice": invoices_api.cancel_invoice(db, ctx.tenant, invoice_id)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ── Voice transcription (audit #17) ───────────────────────────────────────────
# Server-side Whisper fallback for phones without the Web Speech API — the
# transcript rides the SAME classify → propose → confirm flow as typed text,
# so the trust gate is untouched. Voice notes are small; 6 MB ≈ several
# minutes of opus, far beyond a "sold 3 crates" utterance.

MAX_VOICE_BYTES = 6 * 1024 * 1024


@app.post("/transcribe")
def transcribe_voice(file: UploadFile = File(...),
                           user_id: str = Depends(rate_limit.limiter("transcribe", 30, 60))):
    if not llm.configured():
        raise HTTPException(status_code=503, detail=llm.not_configured_message())
    content = file.file.read()
    if len(content) > MAX_VOICE_BYTES:
        raise HTTPException(status_code=413, detail="Voice note too long — keep it under a minute or two.")
    if not content:
        raise HTTPException(status_code=400, detail="Empty audio.")
    try:
        # Groq has a Whisper endpoint; Gemini's OpenAI-compatible layer has no
        # /audio/transcriptions at all and takes the audio inside a chat
        # message instead. llm.transcribe hides which one is behind this.
        text = llm.transcribe(llm.client(), file.filename or "note.webm", content)
    except Exception as exc:  # noqa: BLE001
        logger.error("transcribe error: %s", exc)
        raise HTTPException(status_code=502, detail="Could not transcribe that — try again or type it.")
    if not text:
        raise HTTPException(status_code=422, detail="Didn't catch any speech — try again or type it.")
    return {"ok": True, "text": text}


@app.get("/debtors")
def get_debtors(business_name: Optional[str] = Query(None),
                      ctx: membership.Context = Depends(membership.require_context)):
    """AR aging per customer (audit #15): sent invoices (exact) + the loose
    credit book (credit Sales net of untied payments, oldest-first). Each
    debtor ships with a ready-to-send WhatsApp nudge draft — the owner sends
    it from their own phone."""
    db = _require_db()
    invoices = invoices_api.list_invoices(db, ctx.tenant, business_id=ctx.business_id)
    # Every confirmed entry: what customers owe must add up to the receivables
    # on Home, and the newest 10,000 alone did not for a busy business.
    events = nervous.list_events(db, ctx.tenant, status="confirmed", limit=200000, business_id=ctx.business_id)
    state = twin.get_state(db, ctx.tenant, ctx.business_id)
    sym = "K" if state.get("currency", "ZMW") == "ZMW" else state.get("currency", "K")
    report = debtors_api.aging_report(invoices, events)
    for c in report["customers"]:
        c["nudge"] = debtors_api.nudge_text(c, sym=sym, business_name=business_name)
    return {"ok": True, **report}


@app.get("/invoices/{invoice_id}/share-text")
def invoice_share_text(invoice_id: str, business_name: Optional[str] = Query(None),
                             pay_note: Optional[str] = Query(None),
                             ctx: membership.Context = Depends(membership.require_context)):
    """WhatsApp-ready message for the OWNER to send from their own phone —
    AI-BOS never messages a customer itself (automation.ts precedent).

    A sent invoice carries its tap-to-pay link in the message. The token is
    minted lazily here too, so invoices issued before migration 0025 get one the
    first time they are shared instead of silently going out without a link.
    """
    db = _require_db()
    try:
        inv = invoices_api._get(db, ctx.tenant, invoice_id)
        if inv.get("status") == "sent" and not inv.get("pay_token"):
            try:
                inv = invoices_api.ensure_pay_token(db, ctx.tenant, invoice_id)
            except invoices_api.PaymentLinksNotSetUp:
                pass                      # share without a link rather than not at all
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    url = (invoices_api.build_pay_url(PUBLIC_APP_URL, inv["pay_token"])
           if inv.get("pay_token") and inv.get("status") == "sent" else None)
    return {"ok": True, "text": invoices_api.share_text(inv, business_name, pay_note, url),
            "pay_url": url}


@app.post("/invoices/{invoice_id}/pay-link")
def invoice_pay_link(invoice_id: str, ctx: membership.Context = Depends(membership.require_context)):
    """Mint (or return) the invoice's public payment link, for the owner to copy
    anywhere — SMS, email, a printed QR. Sent invoices only."""
    entitlements.require_feature(ctx.tenant, "invoices")
    db = _require_db()
    try:
        inv = invoices_api.ensure_pay_token(db, ctx.tenant, invoice_id)
    except invoices_api.PaymentLinksNotSetUp as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "url": invoices_api.build_pay_url(PUBLIC_APP_URL, inv["pay_token"])}


# ── The public payment page (migration 0025) ─────────────────────────────────
# Anonymous routes. The token in the path is the ONLY credential, so every one
# of these is throttled and returns invoices_api.public_view() — never a raw
# invoice row. Nothing here trusts a number from the request body: the amount
# charged is always read from the invoice server-side.
#
# THROTTLING IS BY TOKEN AS WELL AS BY IP, and the token limit is the strict
# one. Two reasons IP alone is the wrong axis here:
#   · Zambian mobile carriers sit behind CGNAT, so a whole neighbourhood of
#     legitimate payers can share one address — a tight per-IP limit locks out
#     real customers trying to pay.
#   · The abuse worth stopping is prompt-bombing: `payer_phone` is whatever the
#     caller types, so a valid token could be used to fire repeated mobile-money
#     prompts at someone else's handset. An attacker rotates IPs; they cannot
#     rotate the token, and one invoice has no honest reason to see many payment
#     attempts a minute.

def _client_ip(request: Request) -> str:
    """Best-effort caller identity for throttling. Vercel/Railway put the real
    client first in X-Forwarded-For; fall back to the socket peer."""
    fwd = request.headers.get("x-forwarded-for") or ""
    return (fwd.split(",")[0].strip() or (request.client.host if request.client else "anon"))


def _throttle_public(request: Request, bucket: str, limit: int, window_s: int,
                     token: Optional[str] = None, token_limit: int = 0) -> None:
    """Throttle an anonymous pay route. rate_limit.limiter() can't be used here —
    it keys on an authenticated user, and there isn't one."""
    for identity, cap in ((_client_ip(request), limit),
                          (f"tok:{token}", token_limit) if token and token_limit else (None, 0)):
        if not identity or not cap:
            continue
        try:
            allowed, retry = rate_limit.check(identity, bucket, cap, window_s)
        except Exception as exc:  # noqa: BLE001
            # Fail OPEN, matching rate_limit.py's stated contract: a limiter bug
            # must never stand between a customer and paying an invoice.
            log.warning("[pay] throttle check failed (%s) — allowing", exc)
            continue
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"Too many attempts — please wait about {retry}s and try again.",
                headers={"Retry-After": str(retry)})


def _pay_invoice_or_404(db, token: str) -> Dict[str, Any]:
    try:
        inv = invoices_api.get_by_pay_token(db, token)
    except invoices_api.PaymentLinksNotSetUp as e:
        raise HTTPException(status_code=503, detail=str(e))
    # One message for "no such token" and "token exists but isn't payable" would
    # be tidier, but an owner debugging a link needs to tell them apart, and a
    # 404 here leaks nothing an attacker could use — they already need the token.
    if not inv:
        raise HTTPException(status_code=404, detail="This payment link is not valid.")
    return inv


def _business_brand_for(db, user_id: str) -> tuple[Optional[str], Optional[str]]:
    """Who the payer is being asked to pay, and their mark. Best-effort — a
    missing name or logo just renders the page without it rather than failing
    the payment."""
    try:
        res = (db.table("profiles").select("business_name,logo_url")
               .eq("id", user_id).limit(1).execute())
        rows = getattr(res, "data", None) or []
        row = rows[0] if rows else {}
        return (row.get("business_name") or None), (row.get("logo_url") or None)
    except Exception as e:  # noqa: BLE001
        log.warning("[pay] business brand lookup failed: %s", e)
        return None, None


def _business_name_for(db, user_id: str) -> Optional[str]:
    """Name only — kept for the WhatsApp share text, which has no use for a logo."""
    return _business_brand_for(db, user_id)[0]


@app.get("/pay/{token}")
def public_invoice(token: str, request: Request):
    """What the customer sees. Whitelisted fields only (public_view)."""
    # Generous: a customer refreshing, or a shared carrier IP, must not be locked
    # out of simply LOOKING at what they owe.
    _throttle_public(request, "pay_view", 240, 60, token=token, token_limit=120)
    db = _require_db()
    inv = _pay_invoice_or_404(db, token)
    name, logo = _business_brand_for(db, inv["user_id"])
    return {
        "ok": True,
        "invoice": invoices_api.public_view(inv, name, logo),
        # THIS business's own account decides what the payer is offered.
        "networks": payments.networks_for(payment_accounts.for_owner(db, inv["user_id"]),
                                          inv.get("currency") or "ZMW"),
    }


class PublicPayRequest(BaseModel):
    network: str                      # "mtn" | "airtel" | "zamtel"
    payer_phone: str


# One prompt at a time (audit upgrade 2). A payer who taps Pay again while the
# first request is still on their phone gets a second request, and approving
# both paid twice. A second prompt to the SAME number is refused while the first
# can still be approved; a different number (the first was mistyped, or another
# phone will pay) is allowed.
PROMPT_WAIT_SECONDS = 120


def _prompt_waiting(db, table: str, key_col: str, key_val, phone: str) -> Optional[Dict[str, str]]:
    """The prompt still waiting on this phone, if there is one, as
    {"reference", "message"}. A failed check never stands between a payer
    and paying."""
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(seconds=PROMPT_WAIT_SECONDS)).isoformat()
    try:
        res = (db.table(table).select("reference,payer_phone,created_at").eq(key_col, key_val)
               .eq("status", "pending").gte("created_at", since)
               .order("created_at", desc=True).limit(20).execute())
        rows = getattr(res, "data", None) or []
    except Exception as e:  # noqa: BLE001
        log.info("[pay] prompt check skipped: %s", e)
        return None
    want = payments._normalize_msisdn(phone)
    for r in rows:
        if payments._normalize_msisdn(r.get("payer_phone") or "") == want:
            shown = want[-9:]
            masked = f"0{shown[:2]}••••{shown[-3:]}" if len(shown) == 9 else "that phone"
            return {"reference": str(r.get("reference") or ""), "message": (
                f"A payment request is already on {masked}. Approve it there, or wait 2 minutes "
                "to send a new one, so you are not asked to pay twice.")}
    return None


def _prompt_still_waiting(db, table: str, key_col: str, key_val, phone: str) -> None:
    """Refuse a new prompt to a phone that already has one waiting."""
    waiting = _prompt_waiting(db, table, key_col, key_val, phone)
    if waiting:
        raise HTTPException(status_code=409, detail=waiting["message"])


_MOBILE_MONEY_OFF = ("Paying by mobile money isn’t switched on for this business yet. "
                     "Please pay them directly.")


def _collect_for(db, owner_id: str, network: str, reference: str, amount: float,
                 currency: str, phone: str, table: Optional[str] = None,
                 row: Optional[Dict[str, Any]] = None) -> tuple[str, Optional[payments.Account]]:
    """Start a collection into the account of the business that issued the
    link and nowhere else. Turns every outcome a payer can meet into a plain
    HTTP answer, so the two payment-link routes cannot drift apart.

    Given a `table` and its `row`, the payment is written down as pending
    BEFORE Lenco is asked. Lenco can put the prompt on the payer's phone and
    still answer late or not at all. A payment written down only after the
    answer was one the one-prompt-at-a-time check could not see, so a payer
    told "please try again" was sent a second prompt (29 Nov 2026). Now an
    answer that timed out is "pending": the page waits and asks about the
    reference. Only a request that certainly went nowhere is "failed", and
    then the payer may ask again straight away."""
    if network not in payments.LENCO_NETWORKS:
        raise HTTPException(status_code=400, detail="Choose MTN, Airtel or Zamtel.")
    if not (phone or "").strip():
        raise HTTPException(status_code=400, detail="Enter the phone number to charge.")
    account = payment_accounts.for_owner(db, owner_id)
    if account is None and not payments.SIMULATION_ENABLED:
        raise HTTPException(status_code=503, detail=_MOBILE_MONEY_OFF)
    if table and row is not None:
        record = {**row, "status": "pending"}
        if account is not None:
            record["provider"] = account.provider      # migration 0038
        db.table(table).insert(record).execute()

    def nothing_sent(status_code: int, detail: str) -> HTTPException:
        if table:
            try:
                db.table(table).update({"status": "failed"}).eq("reference", reference).execute()
            except Exception as e:  # noqa: BLE001 (the payer still hears why)
                log.warning("[pay] could not mark %s failed: %s", reference, e)
        return HTTPException(status_code=status_code, detail=detail)

    try:
        state = payments.collect(account, network, reference, amount, currency, phone)
    except payments.CollectRefused as e:
        raise nothing_sent(400, str(e))
    if state == "unconfigured":
        raise nothing_sent(503, _MOBILE_MONEY_OFF)
    if state == "failed":
        raise nothing_sent(502, "Could not reach the mobile money provider. Please try again.")
    return ("pending" if state == "unclear" else state), account


@app.post("/pay/{token}/initiate")
def public_pay_initiate(token: str, body: PublicPayRequest, request: Request):
    """Start a mobile-money collection against this invoice."""
    # The token limit is the real guard against prompt-bombing (see the section
    # note above): 5 attempts a minute is more than any honest payer needs, and
    # it holds however many IPs the caller comes from. The IP cap stays loose so
    # CGNAT doesn't punish a street full of real customers.
    _throttle_public(request, "pay_initiate", 60, 60, token=token, token_limit=5)
    db = _require_db()
    inv = _pay_invoice_or_404(db, token)

    if inv.get("status") == "paid":
        raise HTTPException(status_code=409, detail="This invoice has already been paid. Thank you!")
    if inv.get("status") != "sent":
        raise HTTPException(status_code=409, detail="This invoice is not awaiting payment.")

    # The amount is the INVOICE's, read server-side. The payer's request carries
    # no number a client could tamper with.
    amount = float(inv.get("total") or 0)
    if amount <= 0:
        raise HTTPException(status_code=409, detail="This invoice has nothing to pay.")
    currency = inv.get("currency") or "ZMW"

    reference = str(uuid.uuid4())
    network = (body.network or "").lower()
    _prompt_still_waiting(db, "invoice_payments", "invoice_id", inv["id"], body.payer_phone)

    # PERSISTED, unlike the subscription flow's in-memory dict: the customer may
    # approve the prompt minutes from now and the webhook may land after a
    # deploy. A reference the server forgot is money taken with no invoice
    # settled. See migration 0025. Written before Lenco is asked (_collect_for).
    row = {
        "invoice_id": inv["id"],
        "user_id": inv["user_id"],
        "reference": reference,
        "network": network,
        "payer_phone": (body.payer_phone or "").strip(),
        "amount": amount,
        "currency": currency,
    }
    state, _account = _collect_for(db, inv["user_id"], network, reference, amount,
                                   currency, body.payer_phone, "invoice_payments", row)

    return {"ok": True, "reference": reference, "status": state, "amount": amount, "currency": currency}


def _settle_invoice_payment(db, row: Dict[str, Any], new_status: str) -> str:
    """Apply a resolved collection status once, and settle the invoice on success.

    `settled` is flipped BEFORE the spine event is posted, so a re-poll racing
    the provider webhook cannot post two CustomerPayments for one collection.

    A row already 'successful' but not settled is settled now (the sweep sends
    these). If posting fails for a reason other than the invoice's own state,
    the claim is given back so the sweep tries again: before, it stayed
    claimed and the customer's money never reached the invoice.
    """
    if new_status not in ("successful", "failed"):
        return row.get("status", "pending")
    if new_status == row.get("status") and (new_status == "failed" or row.get("settled")):
        return new_status

    if new_status != row.get("status"):
        db.table("invoice_payments").update({"status": new_status}).eq("id", row["id"]).execute()
        row["status"] = new_status

    if new_status == "successful" and not row.get("settled"):
        # Conditional, so of a poll and a webhook arriving together exactly one
        # flips it and goes on to settle. Reading `settled` and then writing it
        # let both through.
        claimed = (db.table("invoice_payments").update({"settled": True})
                   .eq("id", row["id"]).eq("settled", False).execute())
        if not (getattr(claimed, "data", None) or []):
            return new_status
        row["settled"] = True
        try:
            invoices_api.mark_paid(db, row["user_id"], row["invoice_id"],
                                   method=row["network"], reference=row["reference"])
            log.info("[pay] invoice %s settled by %s %s",
                     row["invoice_id"], row["network"], row["reference"])
        except ValueError as e:
            # The owner pressed "Mark paid" or "Cancel" between the prompt and
            # the confirmation. The customer's money arrived either way, so this
            # must not stop at a log line nobody reads: a second payment for a
            # paid invoice is owed back, and a payment for a cancelled one is
            # money the books do not show. Tell the owner in the app.
            log.warning("[pay] collection %s succeeded but invoice %s was not in "
                        "'sent' state: %s", row["reference"], row["invoice_id"], e)
            try:
                inv = invoices_api._get(db, row["user_id"], row["invoice_id"])
                number, state = inv.get("number") or "an invoice", inv.get("status") or "closed"
                amount = row.get("amount")
                money = " ".join(str(x) for x in (row.get("currency"), amount) if x not in (None, ""))
                notify.record_notification(
                    db, row["user_id"], "invoice_payment_unmatched",
                    f"Payment received for {number}, which is already {state}",
                    f"{row['network'].upper()} mobile money reference {row['reference']}"
                    + (f" for {money}" if amount is not None else "") + ". "
                    + ("The customer may have paid twice. Check and refund if so."
                       if state == "paid" else
                       "The invoice was cancelled, so this money is not in your books. Record it or refund it."),
                    link="/dashboard/invoices",
                    # booking_id is the dedupe key (migration 0030): one alert per collection.
                    meta={"booking_id": row["reference"], "invoice_id": row["invoice_id"]},
                )
            except Exception as ne:  # noqa: BLE001 — telling the owner must never fail the payer
                log.warning("[pay] could not alert the owner about %s: %s", row["reference"], ne)
        except Exception:
            _release_settle_claim(db, "invoice_payments", row)
            raise
    return new_status


def _release_settle_claim(db, table: str, row: Dict[str, Any]) -> None:
    """Hand back a collection's `settled` claim after its posting failed, so the
    payment sweep settles it later instead of the money staying unrecorded."""
    try:
        db.table(table).update({"settled": False}).eq("id", row["id"]).execute()
        row["settled"] = False
        log.error("[pay] %s %s was paid but not recorded; the sweep will retry",
                  table, row.get("reference"))
    except Exception as e:  # noqa: BLE001
        log.error("[pay] %s %s was paid, not recorded, and its claim could not be released: %s",
                  table, row.get("reference"), e)


def _payment_row(db, token: str, reference: str) -> Dict[str, Any]:
    """Fetch a collection, scoped to the invoice the token addresses — so one
    invoice's token can never be used to poll another invoice's payment."""
    inv = _pay_invoice_or_404(db, token)
    res = (db.table("invoice_payments").select("*")
           .eq("reference", reference).eq("invoice_id", inv["id"]).limit(1).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise HTTPException(status_code=404, detail="Unknown payment reference")
    return rows[0]


@app.get("/pay/{token}/status/{reference}")
def public_pay_status(token: str, reference: str, request: Request):
    """Poll a collection. The page calls this every few seconds while the
    customer approves the prompt on their handset."""
    # The page polls every 3s for up to ~3 minutes = ~60 calls per payment. This
    # must never throttle a customer mid-payment, so it is the loosest of the three.
    _throttle_public(request, "pay_status", 600, 60, token=token, token_limit=200)
    db = _require_db()
    row = _payment_row(db, token, reference)

    status = row["status"]
    if status == "pending":
        detail = _collection_detail_for(payment_accounts.for_owner(db, row["user_id"]), row)
        status = _settle_invoice_payment(db, row, _resolved(row, detail))

    return {"ok": True, "reference": reference, "status": status}


# ── Payment links for stays (upgrade 3, migration 0035) ───────────────────────
# The same shape as invoice payment links above: a token in a link the guest
# opens, a mobile money prompt, persisted collections settled exactly once. A
# payment that arrives goes through hospitality.record_link_payment, which is
# update_booking, so the books take it exactly as they take the owner's own
# "Deposit paid" and "Paid in full".

class StayPayLinkRequest(BaseModel):
    amount: Optional[float] = None     # None: everything still owed; a number: a deposit


@app.post("/hospitality/bookings/{booking_id}/pay-link")
def hospitality_booking_pay_link(booking_id: str, body: StayPayLinkRequest = Body(default=None),
                                 ctx: membership.Context = Depends(membership.require_write)):
    """Make the payment link a guest opens to pay for their stay."""
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        out = hospitality_api.ensure_pay_link(db, ctx.tenant, booking_id,
                                              (body.amount if body else None))
    except hospitality_api.StayLinksNotSetUp as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "url": f"{PUBLIC_APP_URL.rstrip('/')}/pay/stay/{out['token']}",
            "owed": out["owed"], "requested": out["requested"]}


class StayPaymentIn(BaseModel):
    amount: float
    paid_on: Optional[str] = None          # YYYY-MM-DD; today when left out
    method: str = "cash"                   # cash | mobile_money | card | bank


@app.get("/hospitality/bookings/{booking_id}/payments")
def hospitality_booking_payments(booking_id: str, ctx: membership.Context = Depends(membership.require_context)):
    """Every payment on a stay, each with its date and method (upgrades 4 and 9)."""
    _require_hospitality(ctx.tenant)
    try:
        return {"ok": True, "payments": hospitality_api.list_booking_payments(_require_db(), ctx.tenant, booking_id)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/hospitality/bookings/{booking_id}/payments")
def hospitality_add_booking_payment(booking_id: str, body: StayPaymentIn,
                                    ctx: membership.Context = Depends(membership.require_write)):
    """Record one payment a guest made: amount, day and how they paid."""
    _staff_may_not_touch_money(ctx)
    _require_hospitality(ctx.tenant)
    try:
        return {"ok": True, **hospitality_api.add_booking_payment(
            _require_db(), ctx.tenant, booking_id, body.amount, body.paid_on, body.method)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/hospitality/bookings/{booking_id}/payments/{event_id}")
def hospitality_remove_booking_payment(booking_id: str, event_id: str,
                                       ctx: membership.Context = Depends(membership.require_write)):
    """Take a payment recorded by mistake off a stay (voided in the books, not erased)."""
    _staff_may_not_touch_money(ctx)
    _require_hospitality(ctx.tenant)
    try:
        return {"ok": True, **hospitality_api.remove_booking_payment(_require_db(), ctx.tenant, booking_id, event_id)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _stay_or_404(db, token: str) -> Dict[str, Any]:
    try:
        booking = hospitality_api.get_by_pay_token(db, token)
    except hospitality_api.StayLinksNotSetUp as e:
        raise HTTPException(status_code=503, detail=str(e))
    if not booking:
        raise HTTPException(status_code=404, detail="This payment link is not valid.")
    return booking


def _unit_name(db, user_id: str, unit_id: Optional[str]) -> Optional[str]:
    if not unit_id:
        return None
    try:
        res = (db.table("units").select("unit_name").eq("id", unit_id)
               .eq("user_id", user_id).limit(1).execute())
        rows = getattr(res, "data", None) or []
        return rows[0].get("unit_name") if rows else None
    except Exception:  # noqa: BLE001 — a nameless unit still takes the payment
        return None


@app.get("/pay/stay/{token}")
def public_stay(token: str, request: Request):
    """What the guest sees: whose place, which dates, what is due."""
    _throttle_public(request, "pay_view", 240, 60, token=token, token_limit=120)
    db = _require_db()
    booking = _stay_or_404(db, token)
    try:
        booking = hospitality_api.attach_guests(db, booking["user_id"], [booking])[0]
    except Exception:  # noqa: BLE001
        pass
    name, logo = _business_brand_for(db, booking["user_id"])
    account = payment_accounts.for_owner(db, booking["user_id"])
    currency = booking.get("currency") or "ZMW"
    return {"ok": True,
            "stay": hospitality_api.public_stay_view(
                booking, _unit_name(db, booking["user_id"], booking.get("unit_id")), name, logo),
            "networks": payments.networks_for(account, currency),
            # Lenco's card window: any bank's Visa or Mastercard.
            "card": payments.card_options(account, currency) is not None,
            # A Lenco test key: nothing real moves, and the page says so.
            "test_mode": bool(account is not None and account.environment == "sandbox")}


def _stay_due_or_409(db, booking: Dict[str, Any]) -> float:
    """What the stay's link asks for now, checked the way every payment route
    must check it: something is due and, for a website request that paying
    confirms, its nights are still free. The amount is the booking's, read
    here. Nothing the guest sends sets it."""
    amount = hospitality_api.amount_due(booking)
    if amount <= 0.005:
        if booking.get("status") in ("declined", "cancelled", "no_show"):
            raise HTTPException(status_code=409, detail="This booking is closed, so it cannot be "
                                                        "paid. Please contact the property.")
        raise HTTPException(status_code=409, detail="Nothing is owed on this stay. Thank you!")
    try:
        hospitality_api.check_bookable(db, booking)
    except hospitality_api.DatesUnavailable as e:
        # The public message: the full one names another guest's dates.
        raise HTTPException(status_code=409, detail=e.public_message)
    return amount


@app.post("/pay/stay/{token}/initiate")
def public_stay_initiate(token: str, body: PublicPayRequest, request: Request):
    """Ask the guest's phone for the amount the link is due."""
    _throttle_public(request, "pay_initiate", 60, 60, token=token, token_limit=5)
    db = _require_db()
    booking = _stay_or_404(db, token)
    amount = _stay_due_or_409(db, booking)
    currency = booking.get("currency") or "ZMW"
    reference = str(uuid.uuid4())
    network = (body.network or "").lower()
    waiting = _prompt_waiting(db, "booking_payments", "booking_id", booking["id"], body.payer_phone)
    if waiting:
        # With that prompt's reference, so the page waits for it. Otherwise a
        # guest who then approves it is left looking at an error.
        return JSONResponse(status_code=409, content={"detail": waiting["message"],
                                                      "reference": waiting["reference"]})
    row = {
        "booking_id": booking["id"], "user_id": booking["user_id"], "reference": reference,
        "network": network, "payer_phone": (body.payer_phone or "").strip(),
        "amount": amount, "currency": currency, "settled": False,
    }
    state, _account = _collect_for(db, booking["user_id"], network, reference, amount,
                                   currency, body.payer_phone, "booking_payments", row)
    return {"ok": True, "reference": reference, "status": state, "amount": amount, "currency": currency}


def _settle_booking_payment(db, row: Dict[str, Any], new_status: str,
                            detail: Optional[Dict[str, Any]] = None) -> str:
    """Apply a resolved status once; on success the booking records the money.
    `settled` is claimed with a conditional write first, so a status check and
    the provider's confirmation cannot both record it. As with invoices, a row
    already 'successful' but not settled is settled now, and a failure to post
    gives the claim back for the sweep.

    `detail` is Lenco's own account of the collection (payments.collection_detail).
    What Lenco says arrived is what is recorded: Lenco's card window is opened
    by the payer's browser with an amount the browser hands it, so the row's
    amount is only what was expected. A website request paid in full confirms
    itself (hospitality.record_link_payment); one paid short, or whose nights
    were taken while the guest paid, is left for the owner, who is told."""
    if new_status not in ("successful", "failed"):
        return row.get("status", "pending")
    if new_status == row.get("status") and (new_status == "failed" or row.get("settled")):
        return new_status
    is_card = row.get("network") == payments.CARD
    expected_currency = str(row.get("currency") or "ZMW").upper()
    unchecked = wrong_currency = False
    if new_status != row.get("status"):
        patch: Dict[str, Any] = {"status": new_status}
        if new_status == "successful":
            got = (detail or {}).get("amount")
            got_currency = (detail or {}).get("currency")
            if got is not None and abs(float(got) - float(row.get("amount") or 0)) > 0.005:
                patch["amount"] = round(float(got), 2)
            if got_currency and got_currency != expected_currency:
                patch["currency"] = got_currency
                wrong_currency = True
            # A card amount only Lenco can vouch for, and Lenco said nothing.
            unchecked = is_card and got is None
        db.table("booking_payments").update(patch).eq("id", row["id"]).execute()
        row.update(patch)
    if new_status != "successful" or row.get("settled"):
        return new_status
    claimed = (db.table("booking_payments").update({"settled": True})
               .eq("id", row["id"]).eq("settled", False).execute())
    if not (getattr(claimed, "data", None) or []):
        return new_status
    row["settled"] = True
    currency = row.get("currency") or "ZMW"
    amount = float(row.get("amount") or 0)
    money = billing_api.money(amount, currency)
    how = payments.paid_by(row.get("network"))
    ref = row["reference"]
    link = f"/dashboard/hospitality?booking={row['booking_id']}"

    def tell(kind: str, title: str, body: str, key: str) -> None:
        try:
            notify.record_notification(db, row["user_id"], kind, title, body,
                                       link=link, meta={"booking_id": key})
        except Exception as e:  # noqa: BLE001 (telling the owner must never fail the payer)
            log.warning("[pay] could not tell the owner about stay payment %s: %s", ref, e)

    if wrong_currency or unchecked:
        tell("booking_payment_unmatched",
             f"A guest paid {money} by {how} that AI-BOS could not check",
             f"Reference {ref}. "
             + ("It came in a different currency from the stay"
                if wrong_currency else "Lenco did not say how much was paid")
             + ", so the booking was not confirmed and the money is not in your books. "
               "Check the payment in Lenco, then confirm the booking and record it, or refund it.",
             f"pay-{ref}")
        return new_status
    try:
        out = hospitality_api.record_link_payment(
            db, row["user_id"], row["booking_id"], amount, reference=ref,
            method="card" if is_card else "mobile_money")
    except hospitality_api.PaidShort as e:
        # The card window was told a smaller amount. Not confirmed, not booked:
        # the owner decides whether to take it as a deposit or refund it.
        tell("booking_payment_unmatched",
             f"A guest paid {money} towards a booking of {billing_api.money(e.due, currency)}",
             f"By {how}, reference {ref}. That is less than the full price, so the booking was "
             "not confirmed and the money is not in your books yet. Confirm the booking and "
             "record the payment, or refund it.",
             f"pay-{ref}")
        return new_status
    except hospitality_api.DatesUnavailable:
        tell("booking_payment_unmatched",
             f"A guest paid {money} but their dates are no longer free",
             f"By {how}, reference {ref}. Another booking took those nights while they were "
             "paying, so the booking was not confirmed and the money is not in your books. "
             "Offer them other dates or another apartment, or refund them.",
             f"pay-{ref}")
        return new_status
    except ValueError as e:
        # Cancelled while the guest was approving. Their money arrived anyway,
        # so the owner must hear about it: it is owed back or to be recorded.
        log.warning("[pay] stay payment %s arrived but booking %s: %s", ref, row["booking_id"], e)
        tell("booking_payment_unmatched",
             f"A guest paid {money} for a stay that is no longer booked",
             f"By {how}, reference {ref}. The stay changed ({e}) while they were paying, so "
             "this money is not in your books. Record it or refund it.",
             f"pay-{ref}")
        return new_status
    except Exception:
        # The books could not take it. Only this releases the claim: a failure
        # telling the owner below must not post the payment a second time.
        _release_settle_claim(db, "booking_payments", row)
        raise

    saved = out["booking"]
    dates = f"{str(saved.get('check_in'))[:10]} to {str(saved.get('check_out'))[:10]}"
    if out.get("confirmed"):
        # The guest paid for a request and it is theirs now: they hear it from
        # the property, as they would when the owner presses Confirm.
        try:
            guest_mail.deliver(db, row["user_id"], saved, "confirmed")
        except Exception as e:  # noqa: BLE001 (deliver never raises; belt and braces)
            log.warning("[pay] confirmed email for %s failed: %s", ref, e)
    if out["applied"] > 0.005:
        applied = billing_api.money(out["applied"], currency)
        if out.get("confirmed"):
            tell("booking_paid_by_link",
                 f"New booking paid and confirmed: {applied}",
                 f"{dates}: the guest paid in full by {how}, reference {ref}. AI-BOS confirmed "
                 "the booking because it was paid, and it is in your books.",
                 f"pay-{ref}")
        else:
            tell("booking_paid_by_link",
                 f"A guest paid {applied} for their stay",
                 f"{dates}: "
                 f"{'paid in full' if saved.get('payment_status') == 'paid' else 'deposit received'} "
                 f"by {how}, reference {ref}. It is in your books.",
                 f"pay-{ref}")
    if out["excess"] > 0.005:
        # Paid twice (two prompts approved), or paid after the owner had
        # recorded the stay as paid. The money arrived and the stay did not
        # owe it, so it is owed back. Never absorbed in silence.
        extra = billing_api.money(out["excess"], currency)
        tell("booking_payment_unmatched",
             f"A guest paid {extra} more than their stay owed",
             f"Paid by {how}, reference {ref}, it brought {money}"
             + (f", of which {billing_api.money(out['applied'], currency)} went to the stay"
                if out["applied"] > 0.005 else ", and the stay was already paid in full")
             + f". The other {extra} is not in your books. Check and refund it if they paid twice.",
             f"over-{ref}")
    return new_status


def _collection_detail_for(account: Optional[payments.Account], row: Dict[str, Any]) -> Dict[str, Any]:
    """Lenco's account of one payment-link collection. A collection that went
    into a business's own account (it has a provider) is only ever answered by
    that account. Disconnected since, the answer is "still pending": never the
    developer-only simulation, which would confirm a booking nobody paid for."""
    if account is None and row.get("provider"):
        return {"status": "pending", "amount": None, "currency": None, "type": None, "found": None}
    created = entitlements._parse_ts(row.get("created_at"))
    return payments.collection_detail(account, row["network"], row["reference"],
                                      created.timestamp() if created else None)


# A mobile money request Lenco has never heard of this long after it was sent
# never reached Lenco (it was lost on the way, or Lenco failed before writing
# it down), so nothing is on the payer's phone and they may ask again. Lenco
# writes a request down the moment it takes it, so this is generous. A card
# reference only reaches Lenco once the guest pays, so a card window is given
# far longer (CARD_WINDOW_SECONDS).
PROMPT_UNHEARD_SECONDS = 90


def _resolved(row: Dict[str, Any], detail: Dict[str, Any]) -> str:
    """The status to settle a still-pending collection with: Lenco's own, or
    "failed" once Lenco has gone long enough without ever hearing of it.
    Lenco's webhook still settles it if Lenco later says it was paid."""
    state = detail.get("status") or "pending"
    if state != "pending" or detail.get("found") is not False:
        return state
    from datetime import datetime, timezone
    created = entitlements._parse_ts(row.get("created_at"))
    limit = CARD_WINDOW_SECONDS if row.get("network") == payments.CARD else PROMPT_UNHEARD_SECONDS
    if created and (datetime.now(timezone.utc) - created).total_seconds() > limit:
        return "failed"
    return state


@app.post("/pay/stay/{token}/card")
def public_stay_card(token: str, request: Request):
    """Start a card payment for what the stay is due.

    AI-BOS keeps the reference and the amount and the page opens Lenco's own
    card window with them, so card details go to Lenco and never touch AI-BOS.
    Any bank's Visa or Mastercard. Whatever the window is told, the booking
    records what Lenco says arrived (_settle_booking_payment). The guest's
    email, which Lenco's window asks for, is typed on the page: it is not
    handed out here to whoever holds the link."""
    _throttle_public(request, "pay_card", 60, 60, token=token, token_limit=5)
    db = _require_db()
    booking = _stay_or_404(db, token)
    amount = _stay_due_or_409(db, booking)
    currency = booking.get("currency") or "ZMW"
    account = payment_accounts.for_owner(db, booking["user_id"])
    card = payments.card_options(account, currency)
    if card is None or account is None:
        raise HTTPException(status_code=503, detail="Paying by card isn’t switched on for this "
                                                    "business yet. Please pay by mobile money.")
    reference = str(uuid.uuid4())
    db.table("booking_payments").insert({
        "booking_id": booking["id"], "user_id": booking["user_id"], "reference": reference,
        "network": payments.CARD, "payer_phone": None, "amount": amount, "currency": currency,
        "status": "pending", "settled": False, "provider": account.provider,
    }).execute()
    name, _logo = _business_brand_for(db, booking["user_id"])
    unit = _unit_name(db, booking["user_id"], booking.get("unit_id"))
    stay = f"{str(booking.get('check_in'))[:10]} to {str(booking.get('check_out'))[:10]}"
    label = ": ".join(p for p in (name, ", ".join(q for q in (unit, stay) if q)) if p)
    return {"ok": True, "reference": reference, "amount": amount, "currency": currency,
            "label": label[:100], **card}


@app.get("/pay/stay/{token}/status/{reference}")
def public_stay_status(token: str, reference: str, request: Request):
    """Poll a stay collection while the guest approves the prompt."""
    _throttle_public(request, "pay_status", 600, 60, token=token, token_limit=200)
    db = _require_db()
    booking = _stay_or_404(db, token)
    res = (db.table("booking_payments").select("*").eq("reference", reference)
           .eq("booking_id", booking["id"]).limit(1).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise HTTPException(status_code=404, detail="Unknown payment reference")
    row = rows[0]
    status = row["status"]
    if status == "pending":
        detail = _collection_detail_for(payment_accounts.for_owner(db, row["user_id"]), row)
        status = _settle_booking_payment(db, row, _resolved(row, detail), detail)
    out = {"ok": True, "reference": reference, "status": status}
    if status == "successful":
        # Paying a website request confirms it. The page says which happened:
        # confirmed, or received and left for the owner (paid short, or the
        # nights went while the guest was paying).
        try:
            now = hospitality_api.get_booking(db, booking["user_id"], booking["id"])
        except ValueError:
            now = booking
        out["booking_status"] = now.get("status")
        out["confirmed"] = now.get("status") in hospitality_api.STAY_STATUSES
    return out


# ── Each business's own payment account (migration 0038) ──────────────────────
# The owner pastes their Lenco API key once in Business profile. From then on
# their invoice and stay payment links collect straight into their own Lenco
# account. The key is checked with Lenco, sealed and never shown again.

class PaymentAccountIn(BaseModel):
    provider: str = "lenco"
    api_key: str


def _lenco_webhook_url() -> Optional[str]:
    base = (os.environ.get("PUBLIC_API_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip()
    return f"{base.rstrip('/')}/payments/lenco/webhook" if base else None


def _payment_account_view(db, owner_id: str) -> Dict[str, Any]:
    try:
        view = payment_accounts.status(db, owner_id)
    except payment_accounts.NotSetUp as e:
        raise HTTPException(status_code=503, detail=str(e))
    return {"ok": True, **view, "webhook_url": _lenco_webhook_url()}


@app.get("/payments/account")
def payment_account_get(ctx: membership.Context = Depends(membership.require_owner)):
    """Is this business taking mobile money into its own account? Never the key."""
    return _payment_account_view(_require_db(), ctx.tenant)


@app.put("/payments/account")
def payment_account_connect(body: PaymentAccountIn, request: Request,
                            ctx: membership.Context = Depends(membership.require_owner)):
    """Check the owner's Lenco key with Lenco, then keep it, sealed."""
    # Each attempt asks Lenco. Capped so this cannot be used to test stolen keys.
    _throttle_public(request, "pay_account", 20, 600, token=ctx.tenant, token_limit=8)
    db = _require_db()
    try:
        payment_accounts.connect(db, ctx.tenant, ctx.actor, body.provider, body.api_key)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except field_crypto.FieldCryptoUnavailable:
        raise HTTPException(status_code=503, detail="The server cannot lock payment keys away yet, "
                                                    "so nothing was saved. The AI-BOS team has to switch this on.")
    except payment_accounts.NotSetUp as e:
        raise HTTPException(status_code=503, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return _payment_account_view(db, ctx.tenant)


class PaymentPublicKeyIn(BaseModel):
    public_key: str


@app.put("/payments/account/public-key")
def payment_account_public_key(body: PaymentPublicKeyIn, request: Request,
                               ctx: membership.Context = Depends(membership.require_owner)):
    """Switch card payments on: the Lenco PUBLIC key opens Lenco's card window
    on the payment page. The secret key is refused here."""
    _throttle_public(request, "pay_account", 20, 600, token=ctx.tenant, token_limit=8)
    db = _require_db()
    try:
        payment_accounts.set_public_key(db, ctx.tenant, body.public_key)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except payment_accounts.NotSetUp as e:
        raise HTTPException(status_code=503, detail=str(e))
    return _payment_account_view(db, ctx.tenant)


@app.delete("/payments/account/public-key")
def payment_account_public_key_clear(ctx: membership.Context = Depends(membership.require_owner)):
    """Switch card payments off. Mobile money carries on."""
    db = _require_db()
    try:
        payment_accounts.clear_public_key(db, ctx.tenant)
    except payment_accounts.NotSetUp as e:
        raise HTTPException(status_code=503, detail=str(e))
    return _payment_account_view(db, ctx.tenant)


@app.delete("/payments/account")
def payment_account_disconnect(ctx: membership.Context = Depends(membership.require_owner)):
    """Stop taking mobile money on this business's links and forget the key."""
    db = _require_db()
    try:
        payment_accounts.disconnect(db, ctx.tenant)
    except payment_accounts.NotSetUp as e:
        raise HTTPException(status_code=503, detail=str(e))
    return _payment_account_view(db, ctx.tenant)


@app.post("/payments/lenco/webhook")
async def lenco_webhook(request: Request):
    """Lenco tells us a collection finished. Signed with the key of the business
    the money went to, so the signature is checked against THAT business's key.
    The event's own "successful" is never believed: Lenco is asked again with
    the business's key and only its answer settles anything."""
    from starlette.concurrency import run_in_threadpool

    raw = await request.body()
    try:
        event = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Not JSON")
    reference = str(((event.get("data") or {}) if isinstance(event, dict) else {}).get("reference") or "")
    if not reference:
        return {"ok": True, "detail": "nothing to settle"}      # e.g. a transfer event
    signature = request.headers.get("x-lenco-signature")

    def settle() -> Dict[str, Any]:
        db = _require_db()
        for table, settle_row in (("invoice_payments", _settle_invoice_payment),
                                  ("booking_payments", _settle_booking_payment)):
            try:
                res = db.table(table).select("*").eq("reference", reference).limit(1).execute()
            except Exception as e:  # noqa: BLE001 (pre-0035 there is no stay table)
                log.info("[lenco] %s lookup failed: %s", table, e)
                continue
            rows = getattr(res, "data", None) or []
            if not rows:
                continue
            row = rows[0]
            account = payment_accounts.for_owner(db, row["user_id"])
            if account is None or not payments.lenco_signature_ok(account.secret, raw, signature):
                raise HTTPException(status_code=403, detail="Invalid signature")
            # A payment let go as never having reached Lenco, or a card window
            # closed off, is asked about again: if Lenco now says it was paid,
            # the money is real and is recorded.
            if row.get("status") not in ("pending", "failed"):
                return {"ok": True, "status": row.get("status")}
            if table == "booking_payments":
                # With what Lenco says arrived: a card amount is the payer's to set.
                detail = payments.collection_detail(account, row["network"], reference)
                return {"ok": True, "status": _settle_booking_payment(db, row, detail["status"], detail)}
            state = payments.collection_status(account, row["network"], reference)
            return {"ok": True, "status": settle_row(db, row, state)}
        # Not one of ours. 200, so Lenco does not retry it for a day.
        return {"ok": True, "detail": "unknown reference"}

    return await run_in_threadpool(settle)


# ── Anomaly auto-investigation (audit #13) ────────────────────────────────────
# Deterministic "what changed" over the caller's own events. Ungated like the
# rest of the Engine-1 sub-features' free preview (see entitlements.py note).

@app.get("/forecast/cash")
def cash_forecast_route(ctx: membership.Context = Depends(membership.require_context)):
    """P10/P50/P90 cash bands from the caller's own monthly history (audit
    #19). Ungated like the other Engine-1 sub-features' free preview."""
    db = _require_db()
    biz = twin._books_for(db, ctx.tenant, ctx.business_id)
    state = twin.get_state(db, ctx.tenant, biz)
    # From the money that actually moved each month, not the profit and loss
    # (books_views.cash_months), so the outlook starts from and moves like the
    # money figure itself.
    events = nervous.list_events(db, ctx.tenant, status="confirmed", limit=200000, business_id=biz)
    return {"ok": True, "forecast": cash_forecast_api.forecast_cash(
        state, cash_months=books_views.cash_months(events))}


# ── The forecast engine: the Forecast page and the 13-week cash plan ─────────
# forecast_engine.py tests several methods on the owner's own months and blends
# the best; outlook.py turns it into the Forecast page; cash_plan.py is the
# Growth plan (known bills and collections, the chance of running short, what
# fixes it, decisions tried on it). 16 October 2026.

@app.get("/forecast/outlook")
def forecast_outlook(tz: int = Query(0, ge=-840, le=840),
                     ctx: membership.Context = Depends(membership.require_context)):
    """Sales, costs and profit for this month and the three after it, with
    their ranges, this month's pace and how accurate the forecast has been.
    Ungated like the other Engine-1 previews; the page gates the detail."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    db = _require_db()
    biz = twin._books_for(db, ctx.tenant, ctx.business_id)
    state = twin.get_state(db, ctx.tenant, biz)
    evs = nervous.list_events(db, ctx.tenant, status="confirmed", limit=200000, business_id=biz,
                              event_types=("Sale",) + outlook_api.COST_TYPES)
    now = _dt.now(_tz.utc) + _td(minutes=tz)
    # The busy and quiet months the owner told AI-BOS, so the page says where
    # they change the reading (seasons.forecast_notes).
    told = interview_api.seasons(interview_api.answers_for(db, ctx.tenant, biz))
    return {"ok": True, "outlook": outlook_api.outlook(state.get("monthly") or [], today=now.isoformat(),
                                                      daily=outlook_api.daily_sales(evs),
                                                      daily_cost=outlook_api.daily_costs(evs),
                                                      seasons=told)}


class MonthsRequest(BaseModel):
    rows: List[Dict[str, Any]]


@app.post("/reports/months")
def read_months(body: MonthsRequest, ctx: membership.Context = Depends(membership.require_context)):
    """Unusual spending and Month by month, read with the busy and quiet
    months the owner told AI-BOS (seasons.py): the months a page shows, as
    {month, revenue, costs} in order. Pure arithmetic on what is sent."""
    if len(body.rows) > 240:
        raise HTTPException(status_code=400, detail="At most 240 months.")
    db = get_db()
    told = interview_api.seasons(interview_api.answers_for(db, ctx.tenant, ctx.business_id))
    return {"ok": True, **seasons_api.read(body.rows, told)}


@app.get("/forecast/track-record")
def forecast_track_record(ctx: membership.Context = Depends(membership.require_context)):
    """What AI-BOS forecast before each month happened (kept once a month by
    the hourly jobs, never rewritten), held against the confirmed books: each
    month's range, the actual, whether it fell inside, and how often it has.
    Next month's sales for everyone who sees the Forecast page; the cash
    plan's week 4 for Growth, owner and accountant. Before migration 0040 it
    answers available: false."""
    db = _require_db()
    with_cash = ctx.role in ("owner", "accountant") and _plan_tier_ok(ctx)
    return {"ok": True, "record": track_record.for_business(db, ctx.tenant, ctx.business_id,
                                                            with_cash=with_cash)}


class SeriesRequest(BaseModel):
    rows: List[Dict[str, Any]]


@app.post("/forecast/series")
def forecast_series(body: SeriesRequest, ctx: membership.Context = Depends(membership.require_context)):
    """The same outlook for figures the owner uploaded rather than recorded:
    every row a finished period. Pure arithmetic on what is sent."""
    if len(body.rows) > 240:
        raise HTTPException(status_code=400, detail="At most 240 periods.")
    told = interview_api.seasons(interview_api.answers_for(get_db(), ctx.tenant, ctx.business_id))
    return {"ok": True, "outlook": outlook_api.outlook(body.rows, complete=True, seasons=told)}


class CashPlanRequest(BaseModel):
    # Left out: the cash cushion the owner gave AI-BOS in the interview, else zero.
    floor: Optional[float] = None
    tz: int = 0
    scenarios: List[Dict[str, Any]] = []


def _plan_tier_ok(ctx: "membership.Context") -> bool:
    return entitlements.can_access(entitlements.tier_detail(ctx.tenant)["tier"], "cash_plan")


@app.get("/forecast/cash-plan")
def cash_plan_route(floor: Optional[float] = Query(None, ge=0, le=1e12), tz: int = Query(0, ge=-840, le=840),
                    ctx: membership.Context = Depends(membership.require_context)):
    """The 13-week cash plan for the business being looked at. Growth sees all
    of it; any other plan sees its own headline risk, so the upgrade is argued
    with the owner's real numbers (FeatureGate's locked-but-visible). With no
    floor, the floor is the cash cushion the owner gave AI-BOS (zero without)."""
    _sees_money(ctx)
    db = _require_db()
    if not _plan_tier_ok(ctx):
        plan = cash_watch.build(db, ctx.tenant, ctx.business_id, tz=tz, floor=floor, paths=300)
        return {"ok": True, "plan": cash_watch.preview(plan)}
    return {"ok": True, "plan": cash_watch.build(db, ctx.tenant, ctx.business_id, tz=tz, floor=floor)}


@app.get("/forecast/cash-watch")
def cash_watch_route(tz: int = Query(0, ge=-840, le=840),
                     ctx: membership.Context = Depends(membership.require_context)):
    """The plan in a sentence, for Home: Growth sees the headline, what is safe
    to spend, what is due out in two weeks and who to ask for money first;
    any other plan its own headline risk. Kept a few minutes per set of books."""
    _sees_money(ctx)
    db = _require_db()
    s = cash_watch.summary(db, ctx.tenant, ctx.business_id, tz=tz)
    if not _plan_tier_ok(ctx):
        if not s.get("ok"):
            return {"ok": True, "watch": {"ok": False, "preview": True, "reason": s.get("reason")}}
        return {"ok": True, "watch": {"ok": True, "preview": True, "chance_short_pct": s["chance_short_pct"],
                                      "chance_words": s["chance_words"], "first_risk_date": s.get("first_risk_date"),
                                      "at_risk": s["chance_short_pct"] >= 5,
                                      "floor": s.get("floor"), "floor_from": s.get("floor_from")}}
    return {"ok": True, "watch": s}


@app.post("/forecast/cash-plan")
def cash_plan_decide(body: CashPlanRequest, ctx: membership.Context = Depends(membership.require_context)):
    """The plan with decisions tried on it (a purchase, a hire, a price or
    spending change, collecting faster, moving a payment), on the same futures
    as the plan itself. Growth."""
    _sees_money(ctx)
    entitlements.require_feature(ctx.tenant, "cash_plan")
    if len(body.scenarios) > 10:
        raise HTTPException(status_code=400, detail="At most 10 decisions at once.")
    if not (-840 <= body.tz <= 840) or (body.floor is not None and body.floor < 0):
        raise HTTPException(status_code=400, detail="tz is minutes from UTC; the floor is zero or more.")
    db = _require_db()
    try:
        plan = cash_watch.build(db, ctx.tenant, ctx.business_id, tz=body.tz, floor=body.floor,
                                scenarios=body.scenarios)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "plan": plan}


@app.get("/forecast/group")
def cash_plan_group(floor: float = Query(0.0, ge=0, le=1e12), tz: int = Query(0, ge=-840, le=840),
                    ctx: membership.Context = Depends(membership.require_owner)):
    """Every business the owner runs, in one cash plan: each one's chance of
    running short, the group's, and where moving money covers a gap. Growth,
    owner only (an accountant is invited to books, not to the whole group)."""
    entitlements.require_feature(ctx.tenant, "cash_plan")
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    db = _require_db()
    today = (_dt.now(_tz.utc) + _td(minutes=tz)).date()
    plans, missing, sym = [], [], "K"
    for biz in businesses_api.list_businesses(db, ctx.tenant):
        books = cash_watch.inputs(db, ctx.tenant, biz.get("id"))
        sym = books["sym"]
        prepared = cash_plan.prepare(books["events"], books["pending"], books["invoices"], books["schedule"],
                                     books["cash"], today, tz, books["monthly_in"])
        if not prepared["ok"]:
            missing.append({"business_id": biz.get("id"), "name": biz.get("name"),
                            "cash_now": round(books["cash"], 2), "reason": prepared["reason"]})
            continue
        sim = cash_plan.simulate(prepared, 600)
        plans.append((biz.get("name") or "Business", biz.get("id"), prepared, sim, cash_plan.balances(sim)))
    out = cash_plan.group(plans, floor, sym) if plans else {"ok": False,
                                                            "reason": "No business has enough history for a plan yet."}
    out["without_plan"] = missing
    return {"ok": True, "group": out}


@app.get("/forecast/cash-plan/bank.pdf")
def cash_plan_bank_pdf(floor: Optional[float] = Query(None, ge=0, le=1e12), tz: int = Query(0, ge=-840, le=840),
                       ctx: membership.Context = Depends(membership.require_context)):
    """The cash flow projection a bank asks for with a loan application
    (bank_pack.py): the money now, 12 months of money in, money out and
    closing cash with their ranges, the 13-week plan, the bills already
    known, money owed and when it is likely in, the regular payments and the
    assumptions. From one read of the books, the same read as the plan's.
    Growth, the owner and the accountant. Falls back to .txt without reportlab."""
    _sees_money(ctx)
    entitlements.require_feature(ctx.tenant, "cash_plan")
    db = _require_db()
    books = cash_watch.inputs(db, ctx.tenant, ctx.business_id)
    plan = cash_watch.build(db, ctx.tenant, ctx.business_id, tz=tz, floor=floor, books=books)
    if not plan.get("ok"):
        raise HTTPException(status_code=409, detail=plan.get("reason") or "Not enough history for a projection yet.")
    from datetime import date as _date
    year = bank_pack.twelve_months(books["months"], books["cash"], _date.fromisoformat(plan["today"]),
                                   plan.get("regular"))
    try:
        name = next((b.get("name") for b in businesses_api.list_businesses(db, ctx.tenant)
                     if b.get("id") == books["business_id"] and b.get("name")), None)
    except Exception as e:  # noqa: BLE001 — the profile's name stands in
        log.info("[bank_pack] business name unreadable for %s: %s", ctx.tenant, e)
        name = None
    doc = bank_pack.document(name or _business_name_for(db, ctx.tenant) or "The business", books, plan, year,
                             plan.get("floor") or 0.0)
    if pdfdoc.available():
        return Response(content=pdfdoc.report(doc["title"], doc["blocks"], [doc["source"]], facts=doc["facts"]),
                        media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{doc["filename"]}.pdf"'})
    return Response(content=pdfdoc.report_text(doc["title"], doc["blocks"], doc["sub"]), media_type="text/plain",
                    headers={"Content-Disposition": f'attachment; filename="{doc["filename"]}.txt"'})


@app.get("/investigate")
def investigate_anomaly(month: Optional[str] = Query(None),
                              ctx: membership.Context = Depends(membership.require_context)):
    db = _require_db()
    events = nervous.list_events(db, ctx.tenant, status="confirmed", limit=200000, business_id=ctx.business_id)
    # A month the owner told AI-BOS runs busy or quiet is not the anomaly explained
    # for being what they said it is.
    told = interview_api.seasons(interview_api.answers_for(db, ctx.tenant, ctx.business_id))
    result = (investigate_api.investigate_month(events, month)
              if month else investigate_api.auto_investigation(events, told))
    return {"ok": True, "investigation": result}


# ── Live customer intelligence: Engine 2 over the spine (audit #5) ────────────

@app.get("/intelligence/customers")
def customers_intelligence(ctx: membership.Context = Depends(membership.require_context)):
    """Engine 2 (RFM/CLV/churn/basket) computed from recorded events — the
    living-model counterpart of the upload flow. Pro feature, same gate."""
    entitlements.require_feature(ctx.tenant, "engine2")
    db = _require_db()
    events = nervous.list_events(db, ctx.tenant, status="confirmed", limit=200000, business_id=ctx.business_id)
    state = twin.get_state(db, ctx.tenant, ctx.business_id)
    sym = "K" if state.get("currency", "ZMW") == "ZMW" else state.get("currency", "K")
    try:
        return {"ok": True, **customer_intel.run_from_events(events, sym)}
    except Exception as exc:  # noqa: BLE001
        logger.error("customers_intelligence error: %s\n%s", exc, traceback.format_exc())
        raise HTTPException(status_code=500, detail=f"Customer intelligence error: {type(exc).__name__}")


# ── Scheduler (meetings, pick-ups, deadlines) ─────────────────────────────────
# Core CRUD is free (like recording — commitments are how AI-BOS learns the
# owner's week). The paid layer is recurrence + reminders, enforced here via
# entitlements so a Free caller can't obtain it by hitting the API directly.

@app.get("/schedule")
def get_schedule(horizon_days: int = Query(60, ge=1, le=366),
                       ctx: membership.Context = Depends(membership.require_context)):
    db = _require_db()
    items = schedule_api.list_items(db, ctx.tenant, horizon_days=horizon_days, business_id=ctx.business_id)
    return {"ok": True, "items": items}


@app.post("/schedule")
def create_schedule_item(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    if schedule_api.wants_paid_features(body):
        entitlements.require_feature(ctx.tenant, "schedule")
    try:
        return {"ok": True, "item": schedule_api.create_item(db, ctx.tenant, body, business_id=ctx.business_id)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/schedule/{item_id}")
def patch_schedule_item(item_id: str, body: Dict[str, Any] = Body(...),
                              ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    if schedule_api.wants_paid_features(body):
        entitlements.require_feature(ctx.tenant, "schedule")
    try:
        return {"ok": True, "item": schedule_api.update_item(db, ctx.tenant, item_id, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class ScheduleStatusRequest(BaseModel):
    status: str
    linked_event_id: Optional[str] = None


@app.post("/schedule/{item_id}/status")
def set_schedule_status(item_id: str, req: ScheduleStatusRequest,
                              ctx: membership.Context = Depends(membership.require_write)):
    """Resolve an item (done/missed/cancelled). Recurring items roll forward to
    their next occurrence; linked_event_id is the record bridge to the spine."""
    db = _require_db()
    try:
        return {"ok": True, "item": schedule_api.set_status(db, ctx.tenant, item_id, req.status, req.linked_event_id)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/schedule/{item_id}/settle")
def settle_schedule_item(item_id: str, ctx: membership.Context = Depends(membership.require_write)):
    """A ticked-off PAYE, NAPSA, NHIMA or levy reminder, put in the books ONCE:
    it confirms the payment payroll drafted for that month, says so when it is
    already paid, and records one of its own only when payroll drafted none.
    The Schedule used to record every ticked-off reminder as a new expense,
    so money already confirmed from payroll was counted twice."""
    db = _require_db()
    res = (db.table("schedule_items").select("*").eq("id", item_id).eq("user_id", ctx.tenant)
           .limit(1).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        raise HTTPException(status_code=404, detail="Reminder not found.")
    import compliance as compliance_api
    try:
        out = compliance_api.settle_reminder(db, ctx.tenant, rows[0], actor_role=ctx.role, actor_id=ctx.actor)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **out}


@app.delete("/schedule/{item_id}")
def remove_schedule_item(item_id: str, ctx: membership.Context = Depends(membership.require_write)):
    db = _require_db()
    schedule_api.delete_item(db, ctx.tenant, item_id)
    return {"ok": True}


# ── Employees & Payroll (Zambian statutory engine) ────────────────────────────
# The employee register is master data (free, like the product catalog). Running
# a pay period — the statutory calculation + posting Salary events — is the paid
# capability, enforced server-side via entitlements ("payroll" → Pro+).

@app.get("/employees")
def get_employees(ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    return {"ok": True, "employees": payroll_api.list_employees(db, ctx.tenant)}


@app.post("/employees")
def create_employee(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    try:
        return {"ok": True, "employee": payroll_api.create_employee(db, ctx.tenant, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/employees/{employee_id}")
def patch_employee(employee_id: str, body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    try:
        return {"ok": True, "employee": payroll_api.update_employee(db, ctx.tenant, employee_id, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/employees/{employee_id}")
def remove_employee(employee_id: str, ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    payroll_api.delete_employee(db, ctx.tenant, employee_id)
    return {"ok": True}


@app.get("/payroll/rates")
def get_payroll_rates(ctx: membership.Context = Depends(membership.require_owner)):
    """The statutory rates AI-BOS applies (transparency — the owner reads, never edits)."""
    return {"ok": True, "rates": payroll_api.public_rates(payroll_api.current_rates(None, "ZMW"))}


class PayrollSettingsIn(BaseModel):
    sdl: Optional[str] = None               # 'auto' | 'pays' | 'exempt'
    # The employer's own numbers: {"tpin", "napsa", "nhima"} (migration 0043).
    employer: Optional[Dict[str, Optional[str]]] = None


@app.get("/payroll/settings")
def get_payroll_settings(period: Optional[str] = Query(None),
                         ctx: membership.Context = Depends(membership.require_owner)):
    """Whether this business pays the Skills Development Levy, and why, and
    the employer numbers every return and leaving paper carries."""
    db = _require_db()
    from datetime import date as _date
    month = period or _date.today().isoformat()[:7]
    try:
        rates = payroll_api.current_rates(f"{payroll_api.valid_period(month)}-15", "ZMW")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "sdl": payroll_api.sdl_for(db, ctx.tenant, month, rates),
            "employer": payroll_api.get_employer(db, ctx.tenant)}


@app.put("/payroll/settings")
def put_payroll_settings(body: PayrollSettingsIn, ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    try:
        if body.sdl is not None:
            payroll_api.set_sdl_setting(db, ctx.tenant, body.sdl)
        if body.employer is not None:
            payroll_api.set_employer(db, ctx.tenant, body.employer)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return get_payroll_settings(None, ctx)


@app.get("/payroll/gratuity")
def get_payroll_gratuity(ctx: membership.Context = Depends(membership.require_owner)):
    """What each person is owed in gratuity, what falls due in the next 60
    days, and the total the business owes its staff."""
    db = _require_db()
    return {"ok": True, **payroll_api.gratuity_book(db, ctx.tenant)}


@app.get("/payroll/leave")
def get_payroll_leave(ctx: membership.Context = Depends(membership.require_owner)):
    """Each person's annual leave: the days owed (at least 2 a month earned,
    less taken and paid out) and what paying them out would cost."""
    db = _require_db()
    return {"ok": True, **payroll_api.leave_book(db, ctx.tenant)}


@app.get("/payroll/min-wages")
def get_payroll_min_wages(ctx: membership.Context = Depends(membership.require_owner)):
    """The minimum wage Orders and their categories, for choosing one per person."""
    import min_wage
    return {"ok": True, "orders": [
        {"order": o, "name": v["name"], "law": v["law"], "effective_from": v["effective_from"],
         "categories": [{**min_wage.category(o, k), "gross": min_wage.gross_minimum(min_wage.category(o, k))}
                        for k in v["categories"]]}
        for o, v in min_wage.ORDERS.items()]}


@app.get("/payroll/checks")
def get_payroll_checks(ctx: membership.Context = Depends(membership.require_owner)):
    """What the law asks of this payroll that is not done yet: gratuity owed
    or missing, contracts ending, numbers the returns need."""
    db = _require_db()
    return {"ok": True, **payroll_api.checks(db, ctx.tenant)}


@app.get("/employees/{employee_id}/leaving-papers.pdf")
def employee_leaving_papers(employee_id: str, ctx: membership.Context = Depends(membership.require_owner)):
    """The papers someone who leaves is owed: the certificate of service
    (Employment Code Act s.59), the pay and tax of the year for ZRA form
    ITF/P13, and the gratuity statement."""
    import payroll_papers
    entitlements.require_feature(ctx.tenant, "payroll")
    db = _require_db()
    emp = next((e for e in payroll_api.list_employees(db, ctx.tenant) if str(e.get("id")) == employee_id), None)
    if emp is None:
        raise HTTPException(status_code=404, detail="That person is not on your staff list.")
    slips = payroll_api.payslip_history(db, ctx.tenant).get(employee_id) or []
    doc = payroll_papers.leaving_papers_doc(emp, slips, payroll_api.get_employer(db, ctx.tenant))
    content, media, name = payroll_papers.render(doc)
    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@app.get("/payroll/runs/{run_id}/recheck")
def recheck_payroll_run(run_id: str, ctx: membership.Context = Depends(membership.require_owner)):
    """A past run worked out again with today's rules: what was deducted too
    much or too little, person by person. Changes nothing."""
    db = _require_db()
    try:
        return {"ok": True, "recheck": payroll_api.recheck_run(db, ctx.tenant, run_id)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/payroll/runs/{run_id}/corrections")
def draft_payroll_corrections(run_id: str, ctx: membership.Context = Depends(membership.require_owner)):
    """What a past run still owes ZRA, NAPSA and NHIMA, drafted as payments
    waiting for the owner to confirm when they pay. Once per run and
    authority; what was paid too much is explained, never drafted; nothing on
    the run, its payslips or its wages changes. Owner only, like running payroll."""
    entitlements.require_feature(ctx.tenant, "payroll")
    db = _require_db()
    try:
        return {"ok": True, "corrections": payroll_api.draft_corrections(db, ctx.tenant, run_id)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/payroll/runs")
def get_payroll_runs(ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    return {"ok": True, "runs": payroll_api.list_runs(db, ctx.tenant)}


@app.get("/payroll/runs/{run_id}")
def get_payroll_run(run_id: str, ctx: membership.Context = Depends(membership.require_owner)):
    db = _require_db()
    try:
        return {"ok": True, "run": payroll_api.get_run(db, ctx.tenant, run_id)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/payroll/runs/{run_id}/compliance-text")
def payroll_compliance_text(run_id: str, business_name: Optional[str] = Query(None),
                                  ctx: membership.Context = Depends(membership.require_owner)):
    """A shareable monthly statutory summary — PAYE/NAPSA/NHIMA owed for the
    period (audit #66). Owner sends/keeps it; nothing is auto-filed."""
    entitlements.require_feature(ctx.tenant, "payroll")
    db = _require_db()
    try:
        run = payroll_api.get_run(db, ctx.tenant, run_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True, "text": payroll_api.compliance_text(run, business_name)}


@app.get("/payroll/runs/{run_id}/payslip.pdf")
def payslip_pdf(run_id: str, employee_id: str = Query(...),
                      business_name: Optional[str] = Query(None),
                      ctx: membership.Context = Depends(membership.require_owner)):
    """Printable payslip PDF (audit #26): the pay, every deduction with its
    reason, the employer's share, the gratuity and the tax year so far
    (payroll_papers.payslip_doc). Falls back to .txt if the PDF lib isn't
    available in this environment."""
    import payroll_papers
    entitlements.require_feature(ctx.tenant, "payroll")
    db = _require_db()
    try:
        run = payroll_api.get_run(db, ctx.tenant, run_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    slip = next((s for s in run.get("payslips") or [] if str(s.get("employee_id")) == employee_id), None)
    if slip is None:
        raise HTTPException(status_code=404, detail="No payslip for that employee in this run.")
    slip = {**slip, "period": slip.get("period") or run.get("period"), "pay_date": run.get("pay_date")}
    employer = payroll_api.get_employer(db, ctx.tenant)
    employer["name"] = business_name or employer.get("name")
    employee = next((e for e in payroll_api.list_employees(db, ctx.tenant)
                     if str(e.get("id")) == employee_id), None)
    content, media, name = payroll_papers.render(payroll_papers.payslip_doc(slip, employee, employer))
    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@app.get("/payroll/runs/{run_id}/compliance.pdf")
def compliance_pdf(run_id: str, business_name: Optional[str] = Query(None),
                         ctx: membership.Context = Depends(membership.require_owner)):
    """Printable statutory tax pack PDF (audit #66): what goes to ZRA, NAPSA
    and NHIMA by the 10th, and each person as each monthly return lists them."""
    import payroll_papers
    entitlements.require_feature(ctx.tenant, "payroll")
    db = _require_db()
    try:
        run = payroll_api.get_run(db, ctx.tenant, run_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    employer = payroll_api.get_employer(db, ctx.tenant)
    employer["name"] = business_name or employer.get("name")
    doc = payroll_papers.tax_pack_doc(run, payroll_api.list_employees(db, ctx.tenant), employer)
    content, media, name = payroll_papers.render(doc)
    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@app.get("/payroll/runs/{run_id}/payslip-text")
def payslip_share_text(run_id: str, employee_id: str = Query(...),
                             business_name: Optional[str] = Query(None),
                             ctx: membership.Context = Depends(membership.require_owner)):
    """WhatsApp-ready payslip for one employee (audit #26) — the owner sends
    it from their own phone, like invoice and debtor sharing."""
    entitlements.require_feature(ctx.tenant, "payroll")
    db = _require_db()
    try:
        run = payroll_api.get_run(db, ctx.tenant, run_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    slip = next((s for s in run.get("payslips") or []
                 if str(s.get("employee_id")) == employee_id), None)
    if slip is None:
        raise HTTPException(status_code=404, detail="No payslip for that employee in this run.")
    slip = {**slip, "period": slip.get("period") or run.get("period"), "pay_date": run.get("pay_date")}
    return {"ok": True, "text": payroll_api.payslip_text(slip, business_name)}


# ── Payslips to the staff themselves (payslip_delivery.py, migration 0042) ────
# Each person's payslip by email from AI-BOS (PDF attached, replies to the
# owner) or on WhatsApp from the owner's own phone, and a record of who has
# theirs. Owner only and the payroll plan, like the payslip PDF itself.

def _payslip_run(ctx: membership.Context, run_id: str):
    entitlements.require_feature(ctx.tenant, "payroll")
    db = _require_db()
    try:
        run = payroll_api.get_run(db, ctx.tenant, run_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    contacts = notify._owner_contacts(db, ctx.tenant)
    return db, run, payroll_api.list_employees(db, ctx.tenant), contacts


@app.get("/payroll/runs/{run_id}/delivery")
def payslip_delivery_status(run_id: str, ctx: membership.Context = Depends(membership.require_owner)):
    """Everyone on the run: their email and phone, a WhatsApp link with their
    payslip already written, and whether theirs has gone."""
    import payslip_delivery
    _db, run, employees, contacts = _payslip_run(ctx, run_id)
    people = payslip_delivery.people(run, employees, contacts.get("name"))
    return {"ok": True, "period": run.get("period"), "people": people,
            **payslip_delivery.summary(people),
            "email_channel": "live" if notify.email_enabled() else "not configured"}


class SendPayslipsRequest(BaseModel):
    again: bool = False                     # send to people who already have theirs too
    employee_id: Optional[str] = None       # one person only


@app.post("/payroll/runs/{run_id}/send-payslips")
def send_payslips(run_id: str, body: SendPayslipsRequest = Body(default=None),
                  ctx: membership.Context = Depends(membership.require_owner)):
    """Email each person on the run their payslip, with the PDF attached."""
    import payslip_delivery
    db, run, employees, contacts = _payslip_run(ctx, run_id)
    body = body or SendPayslipsRequest()
    out = payslip_delivery.send_by_email(db, ctx.tenant, run, employees, contacts.get("name"),
                                         contacts.get("email"), again=body.again,
                                         employee_id=body.employee_id)
    return {"ok": True, **out}


class PayslipSharedRequest(BaseModel):
    via: str = "whatsapp"


@app.post("/payroll/runs/{run_id}/payslips/{employee_id}/shared")
def payslip_shared(run_id: str, employee_id: str, body: PayslipSharedRequest = Body(default=None),
                   ctx: membership.Context = Depends(membership.require_owner)):
    """The owner opened this person's payslip in WhatsApp from AI-BOS."""
    import payslip_delivery
    db, _run, _employees, _contacts = _payslip_run(ctx, run_id)
    try:
        when = payslip_delivery.mark_sent(db, ctx.tenant, run_id, employee_id,
                                          (body.via if body else "whatsapp"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "sent_at": when}


class PayrollRunRequest(BaseModel):
    period: str                             # 'YYYY-MM'
    pay_date: Optional[str] = None
    preview: bool = False                   # compute-only, no persistence, no events
    # This month's own, per employee id: basic / allowances actually earned,
    # extra_pay + extra_note, leave_days paid out, pay_gratuity (payroll.clean_changes).
    changes: Optional[Dict[str, Dict[str, Any]]] = None


@app.delete("/payroll/runs/{run_id}")
def delete_payroll_run(run_id: str, wages_never_paid: bool = Query(False),
                       ctx: membership.Context = Depends(membership.require_owner)):
    """Undo a run made by mistake: its wages voided in the books, its unpaid tax
    drafts voided, loan instalments given back, the month free to run again.
    Owner only, like running payroll. A run whose wages are in the books as
    PAID is refused (409, code paid_wages) unless wages_never_paid: deleting it
    put paid wages back into a live account's money figure."""
    db = _require_db()
    try:
        return {"ok": True, **payroll_api.delete_run(db, ctx.tenant, run_id, wages_never_paid=wages_never_paid)}
    except payroll_api.PaidWages as e:
        raise HTTPException(status_code=409, detail={"code": "paid_wages", "message": str(e),
                                                     "amount": e.amount, "paid_on": e.days})
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


class PayWagesRequest(BaseModel):
    paid_on: Optional[str] = None           # YYYY-MM-DD; today when left out


@app.post("/payroll/runs/{run_id}/pay")
def pay_payroll_wages(run_id: str, body: PayWagesRequest = Body(default=None),
                      ctx: membership.Context = Depends(membership.require_owner)):
    """The run's wages that wait for payday, paid now: into the books as paid
    on that day and out of the money figure. Owner only."""
    db = _require_db()
    try:
        return {"ok": True, **payroll_api.pay_wages_now(db, ctx.tenant, run_id, body.paid_on if body else None)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/payroll/run")
def run_payroll(req: PayrollRunRequest, ctx: membership.Context = Depends(membership.require_owner)):
    """Compute a pay period. Preview is free (the on-screen table); committing —
    which posts Salary events into the books — is the Pro+ payroll capability."""
    db = _require_db()
    try:
        if req.preview:
            return {"ok": True, "preview": payroll_api.preview_run(db, ctx.tenant, req.period, req.pay_date,
                                                                   req.changes)}
        entitlements.require_feature(ctx.tenant, "payroll")
        run = payroll_api.run_payroll(db, ctx.tenant, req.period, req.pay_date, req.changes)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "run": run, "reminders_set": _reminders_with_first_run(db, ctx)}


# ── Business identity lookup (Setup Wizard "is this you?") ───────────────────
# READ-ONLY and write-free: this suggests, the owner decides, and the client
# PATCHes their own profile only after they tap "Yes, that's my business".
# Throttled hard because every miss costs a Places call: the wizard debounces
# to a pause in typing, and identity.py caches identical queries in-process.
@app.get("/identity/lookup")
def identity_lookup(
    q: str = Query(..., min_length=2, max_length=120),
    country: str = Query("ZM", max_length=2),
    phone: Optional[str] = Query(None, max_length=32),
    user_id: str = Depends(rate_limit.limiter("identity_lookup", 15, 60)),
):
    """Find the caller's business online so setup can fill itself.

    `configured` is reported separately from an empty `candidates` list so the
    wizard can tell "we looked and found nothing" (→ offer to get them listed)
    apart from "this deployment has no PLACES_API_KEY" (→ say nothing at all).
    """
    if not identity_api.available():
        return {"ok": True, "configured": False, "candidates": []}
    return {
        "ok": True,
        "configured": True,
        "candidates": identity_api.search(q, country, phone),
    }


# ── Hospitality (short-let PMS) — Phase 1: properties & units ─────────────────
# Hospitality is a distinct paid vertical (not core finance master data), so the
# WHOLE module is gated on the "hospitality" capability — a Free finance user
# does not get a free PMS. One guard, applied on every route below.
#
# The argument is the TENANT, not the caller. Every route here scopes on
# ctx.tenant, so a receptionist invited to the property sees the property they
# actually work at, and is charged against the plan the owner pays for. When
# these routes scoped on the caller's own id, an invited member of staff got a
# blank calendar and an invitation to upgrade a business they do not own.
def _require_hospitality(tenant_id: str):
    entitlements.require_feature(tenant_id, "hospitality")


@app.get("/hospitality/properties")
def hospitality_list_properties(ctx: membership.Context = Depends(membership.require_context)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    return {"ok": True, "properties": hospitality_api.list_properties(db, ctx.tenant)}


@app.post("/hospitality/properties")
def hospitality_create_property(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "property": hospitality_api.create_property(db, ctx.tenant, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/hospitality/properties/{property_id}")
def hospitality_get_property(property_id: str, ctx: membership.Context = Depends(membership.require_context)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "property": hospitality_api.get_property(db, ctx.tenant, property_id)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.patch("/hospitality/properties/{property_id}")
def hospitality_patch_property(property_id: str, body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "property": hospitality_api.update_property(db, ctx.tenant, property_id, body)}
    except hospitality_api.SetupRequired as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/hospitality/properties/{property_id}/guest-emails")
def hospitality_guest_email_status(property_id: str,
                                         ctx: membership.Context = Depends(membership.require_context)):
    """How this property writes to its guests, and who the guest will see it from."""
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        prop = hospitality_api.get_property(db, ctx.tenant, property_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True, **guest_mail.status(prop)}


@app.post("/hospitality/properties/{property_id}/guest-emails/samples")
def hospitality_guest_email_samples(property_id: str,
                                          ctx: membership.Context = Depends(membership.require_write)):
    """All three guest emails, filled with example details, to the person asking.

    So the owner reads exactly what a guest will get before switching it on,
    and learns from their own inbox whether their domain is verified.
    """
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return guest_mail.send_samples(db, ctx.tenant, ctx.actor, property_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/hospitality/properties/{property_id}")
def hospitality_delete_property(property_id: str, ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    hospitality_api.delete_property(db, ctx.tenant, property_id)
    return {"ok": True}


@app.get("/hospitality/units")
def hospitality_list_units(property_id: Optional[str] = Query(None), ctx: membership.Context = Depends(membership.require_context)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    return {"ok": True, "units": hospitality_api.list_units(db, ctx.tenant, property_id)}


@app.post("/hospitality/units")
def hospitality_create_unit(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "unit": hospitality_api.create_unit(db, ctx.tenant, body.get("property_id"), body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/hospitality/units/{unit_id}")
def hospitality_get_unit(unit_id: str, ctx: membership.Context = Depends(membership.require_context)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "unit": hospitality_api.get_unit(db, ctx.tenant, unit_id)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.patch("/hospitality/units/{unit_id}")
def hospitality_patch_unit(unit_id: str, body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "unit": hospitality_api.update_unit(db, ctx.tenant, unit_id, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/hospitality/units/{unit_id}")
def hospitality_delete_unit(unit_id: str, ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    hospitality_api.delete_unit(db, ctx.tenant, unit_id)
    return {"ok": True}


# ── Hospitality Phase 2: guests, bookings, availability, expenses ─────────────

# Guests — id_document_number is sealed at rest; the raw value is only ever
# returned on an explicit ?reveal=true single-guest read (owner path).
@app.get("/hospitality/guests")
def hospitality_list_guests(search: Optional[str] = Query(None), ctx: membership.Context = Depends(membership.require_context)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    return {"ok": True, "guests": hospitality_api.list_guests(db, ctx.tenant, search)}


@app.post("/hospitality/guests")
def hospitality_create_guest(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "guest": hospitality_api.create_guest(db, ctx.tenant, body)}
    except hospitality_api.field_crypto.FieldCryptoUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/hospitality/guests/{guest_id}")
def hospitality_get_guest(guest_id: str, reveal: bool = Query(False), ctx: membership.Context = Depends(membership.require_context)):
    _require_hospitality(ctx.tenant)
    # The rest of the guest record is what staff need to run a stay. The sealed
    # ID document number is not: it is a passport or an NRC, kept encrypted for
    # a reason, and widening who may unseal it should be a decision rather than
    # a side effect of letting staff into the module at all.
    if reveal and not ctx.is_owner:
        raise HTTPException(
            status_code=403,
            detail="Only the business owner can reveal a guest's ID document number.",
        )
    db = _require_db()
    try:
        return {"ok": True, "guest": hospitality_api.get_guest(db, ctx.tenant, guest_id, reveal=reveal)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.patch("/hospitality/guests/{guest_id}")
def hospitality_patch_guest(guest_id: str, body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "guest": hospitality_api.update_guest(db, ctx.tenant, guest_id, body)}
    except hospitality_api.field_crypto.FieldCryptoUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/hospitality/guests/{guest_id}")
def hospitality_delete_guest(guest_id: str, ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    hospitality_api.delete_guest(db, ctx.tenant, guest_id)
    return {"ok": True}


@app.get("/hospitality/guests/{guest_id}/bookings")
def hospitality_guest_bookings(guest_id: str, ctx: membership.Context = Depends(membership.require_context)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    return {"ok": True, "bookings": hospitality_api.list_guest_bookings(db, ctx.tenant, guest_id)}


# Bookings — the P0 core loop. A confirmed booking posts a Sale to the spine and
# a double-booking is blocked at write time.
@app.get("/hospitality/bookings")
def hospitality_list_bookings(
    unit_id: Optional[str] = Query(None), status: Optional[str] = Query(None),
    from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = Query(None),
    statuses: Optional[str] = Query(None, description="comma-separated, e.g. pending,confirmed"),
    source: Optional[str] = Query(None), search: Optional[str] = Query(None),
    order: str = Query("check_in"), limit: Optional[int] = Query(None),
    newest_first: Optional[bool] = Query(None),
    ctx: membership.Context = Depends(membership.require_context),
):
    """Bookings, each carrying the guest it belongs to.

    Every booking used to come back with a bare guest_id, so the calendar drew
    each stay as an anonymous coloured cell and the owner could not see who a
    request was from without leaving the page.
    """
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "bookings": hospitality_api.list_bookings(
            db, ctx.tenant, unit_id, status, from_, to,
            statuses=[x.strip() for x in statuses.split(",") if x.strip()] if statuses else None,
            source=source, search=search, order=order, limit=limit,
            newest_first=newest_first,
        )}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/hospitality/bookings")
def hospitality_create_booking(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _staff_may_not_touch_money(ctx, {k: v for k, v in body.items() if k in BOOKING_MONEY_FIELDS and k not in ("total_amount", "currency", "payment_method")})
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "booking": hospitality_api.create_booking(db, ctx.tenant, body)}
    except hospitality_api.DatesUnavailable as e:
        # 409, not 400. The request was well formed; somebody else got there
        # first. A client cannot tell those apart from a shared status code, and
        # a website that cannot tell them apart tells the guest their booking
        # was not received.
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/hospitality/availability")
def hospitality_availability(
    unit_id: str = Query(...),
    from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = Query(None),
    ctx: membership.Context = Depends(membership.require_context),
):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, **hospitality_api.availability(db, ctx.tenant, unit_id, from_, to)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/hospitality/bookings/{booking_id}")
def hospitality_get_booking(booking_id: str, ctx: membership.Context = Depends(membership.require_context)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        booking = hospitality_api.get_booking(db, ctx.tenant, booking_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    # With the guest, as the list returns it. The bookings list opens a stay
    # through here, and without the join the panel showed no name, phone or
    # email for a booking whose guest was on file.
    try:
        booking = hospitality_api.attach_guests(db, ctx.tenant, [booking])[0]
    except Exception as e:  # noqa: BLE001 — the booking itself still opens
        log.warning("[hospitality] guest join failed for booking %s: %s", booking_id, e)
    return {"ok": True, "booking": booking}


@app.patch("/hospitality/bookings/{booking_id}")
def hospitality_patch_booking(booking_id: str, body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _staff_may_not_touch_money(ctx, body)
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "booking": hospitality_api.update_booking(db, ctx.tenant, booking_id, body)}
    except hospitality_api.DatesUnavailable as e:
        # The edit path was the one booking route left flattening a clash to
        # 400, so moving a stay onto occupied nights read as malformed input.
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/hospitality/bookings/{booking_id}/confirm")
def hospitality_confirm_booking(booking_id: str, ctx: membership.Context = Depends(membership.require_write)):
    """Accept a request. This is what puts the stay in the books.

    The dashboard could cancel a booking and could not accept one, so a request
    arriving from the property's own website had nowhere to go.
    """
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        before = hospitality_api.get_booking(db, ctx.tenant, booking_id)
        booking = hospitality_api.confirm_booking(db, ctx.tenant, booking_id)
    except hospitality_api.DatesUnavailable as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Only on the press that actually changed it. Confirming twice is harmless
    # to the calendar and must be harmless to the guest's inbox too.
    guest_email = (guest_mail.deliver(db, ctx.tenant, booking, "confirmed")
                   if before.get("status") != "confirmed" else None)
    return {"ok": True, "booking": booking, "guest_email": guest_email}


@app.post("/hospitality/bookings/{booking_id}/decline")
def hospitality_decline_booking(booking_id: str, body: Dict[str, Any] = Body(default={}),
                                      ctx: membership.Context = Depends(membership.require_write)):
    """Turn down a request that was never agreed to. Frees the dates, records a
    reason, and touches nothing in the books because nothing was ever posted."""
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        booking = hospitality_api.decline_booking(
            db, ctx.tenant, booking_id, (body or {}).get("reason"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # decline_booking only accepts a waiting request, so reaching here IS the
    # change. The owner's reason is never sent: it is their private note.
    guest_email = guest_mail.deliver(db, ctx.tenant, booking, "declined")
    return {"ok": True, "booking": booking, "guest_email": guest_email}


class CancelStayRequest(BaseModel):
    refund: bool = False       # False keeps what was paid as income (upgrade 5)


@app.post("/hospitality/bookings/{booking_id}/cancel")
def hospitality_cancel_booking(booking_id: str, body: CancelStayRequest = Body(default=None),
                               ctx: membership.Context = Depends(membership.require_write)):
    _staff_may_not_touch_money(ctx)
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "booking": hospitality_api.cancel_booking(
            db, ctx.tenant, booking_id, refund=bool(body and body.refund))}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# Expenses — every cost posts an Expense to the spine, feeding engine.py P&L.
@app.get("/hospitality/expenses")
def hospitality_list_expenses(
    property_id: Optional[str] = Query(None), unit_id: Optional[str] = Query(None),
    from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = Query(None),
    category: Optional[str] = Query(None), ctx: membership.Context = Depends(membership.require_context),
):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    return {"ok": True, "expenses": hospitality_api.list_expenses(db, ctx.tenant, property_id, unit_id, from_, to, category)}


@app.post("/hospitality/expenses")
def hospitality_create_expense(body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _staff_may_not_touch_money(ctx)
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "expense": hospitality_api.create_expense(db, ctx.tenant, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/hospitality/expenses/{expense_id}")
def hospitality_patch_expense(expense_id: str, body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _staff_may_not_touch_money(ctx)
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "expense": hospitality_api.update_expense(db, ctx.tenant, expense_id, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/hospitality/expenses/{expense_id}")
def hospitality_delete_expense(expense_id: str, ctx: membership.Context = Depends(membership.require_write)):
    _staff_may_not_touch_money(ctx)
    _require_hospitality(ctx.tenant)
    db = _require_db()
    hospitality_api.delete_expense(db, ctx.tenant, expense_id)
    return {"ok": True}


# ── Hospitality Phase 3: iCal channel sync ───────────────────────────────────
# Channels carry a unit's OTA links: an import URL we pull nightly, and an export
# token that serves a public .ics feed every OTA imports — the interim channel
# manager that fixes "conflicting availability" without full OTA API partnership.
@app.get("/hospitality/units/{unit_id}/channels")
def hospitality_list_channels(unit_id: str, ctx: membership.Context = Depends(membership.require_context)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "channels": hospitality_api.list_channels(db, ctx.tenant, unit_id)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/hospitality/units/{unit_id}/channels")
def hospitality_create_channel(unit_id: str, body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "channel": hospitality_api.create_channel(db, ctx.tenant, unit_id, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/hospitality/channels/{channel_id}")
def hospitality_patch_channel(channel_id: str, body: Dict[str, Any] = Body(...), ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "channel": hospitality_api.update_channel(db, ctx.tenant, channel_id, body)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/hospitality/channels/{channel_id}")
def hospitality_delete_channel(channel_id: str, ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    hospitality_api.delete_channel(db, ctx.tenant, channel_id)
    return {"ok": True}


@app.post("/hospitality/channels/{channel_id}/rotate-token")
def hospitality_rotate_token(channel_id: str, ctx: membership.Context = Depends(membership.require_write)):
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "channel": hospitality_api.rotate_export_token(db, ctx.tenant, channel_id)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/hospitality/channels/{channel_id}/sync")
def hospitality_sync_channel(channel_id: str, ctx: membership.Context = Depends(membership.require_write)):
    """Manual 'sync now' — pull this channel's OTA feed into the calendar."""
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        return {"ok": True, "result": hospitality_api.sync_channel(db, ctx.tenant, channel_id)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/hospitality/units/{unit_id}/ical-export.ics")
def hospitality_ical_export_authed(unit_id: str, ctx: membership.Context = Depends(membership.require_context)):
    """Authenticated export — owner preview of a unit's outbound feed."""
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        ics = hospitality_api.ical_export_for_unit(db, ctx.tenant, unit_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return Response(content=ics, media_type="text/calendar")


@app.get("/hospitality/ical/{token}.ics")
def hospitality_ical_public_feed(token: str):
    """
    PUBLIC iCal feed for OTAs to import — no auth, no entitlement gate: the
    unguessable token is the capability. Exposes only occupied dates + "Reserved",
    never guest PII. This is the endpoint an OTA's "import calendar" field points at.
    """
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Persistence is not configured")
    try:
        ics = hospitality_api.ical_export_by_token(db, token)
    except ValueError:
        raise HTTPException(status_code=404, detail="Feed not found.")
    return Response(content=ics, media_type="text/calendar")


# ── Payments nobody is watching ──────────────────────────────────────────────
#
# A mobile money payment is only ever confirmed when something asks the
# provider. That was the customer's own page, polling. Close the checkout (or
# the invoice payment page) before approving the prompt on the phone and the
# money leaves their wallet while nothing ever asks: the plan is not switched
# on and the invoice is not settled. The provider's callback cannot rescue it
# either, because MTN and Airtel cannot send our secret header.
#
# So the server asks too: every few minutes, for payments still pending from
# the last two days, through the same _settle paths the pages use (their
# conditional claims make a page and the sweep safe to race).

PAYMENTS_SWEEP_SECONDS = int(os.environ.get("PAYMENTS_SWEEP_SECONDS", "300"))
PAYMENTS_SWEEP_HOURS = 48
# A card payment Lenco has never heard of this long after its window opened
# was never made: the guest closed the window, or opened a new one.
CARD_WINDOW_SECONDS = 2 * 3600


def sweep_pending_payments(db) -> dict:
    if db is None:
        return {"ok": True, "skipped": "no database"}
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(hours=PAYMENTS_SWEEP_HOURS)).isoformat()
    out = {"ok": True, "subscriptions": 0, "invoices": 0, "stays": 0, "errors": 0}

    # Plan payments went through the platform's own MTN/Airtel keys, so there
    # is nothing to ask while those are off. Invoice and stay payments are
    # checked below whatever the platform has: each went into its business's
    # own account and is asked about with that business's key.
    platform_live = any(payments.configured_networks().values()) or payments.SIMULATION_ENABLED
    accounts: Dict[str, Optional[payments.Account]] = {}

    def business_detail(row) -> dict:
        owner = row.get("user_id")
        if owner not in accounts:
            accounts[owner] = payment_accounts.for_owner(db, owner)
        return _collection_detail_for(accounts[owner], row)

    try:
        subs = (db.table("subscription_payments").select("*").eq("status", "pending")
                .gte("created_at", since).limit(200).execute()) if platform_live else None
        for row in getattr(subs, "data", None) or []:
            try:
                rec = PAYMENTS.get(row["reference"]) or _sub_row_to_rec(row)
                PAYMENTS.setdefault(row["reference"], rec)
                before = rec.get("status")
                _settle(rec, payments.status(rec["network"], rec["reference"], rec.get("created_at")))
                out["subscriptions"] += rec.get("status") != before
            except Exception as e:  # noqa: BLE001 — one bad row must not stop the rest
                out["errors"] += 1
                log.warning("[payments] sweep of %s failed: %s", row.get("reference"), e)
    except Exception as e:  # noqa: BLE001 — pre-0033: no table to sweep
        log.info("[payments] subscription sweep skipped: %s", e)

    # Paid but not finished: the money is in, and the plan was not switched on
    # or the invoice or stay was not marked paid (a write failed, or the server
    # stopped half way). Nothing asks the provider again; the answer is known.
    # Without this, only rows still 'pending' were ever looked at, so a payment
    # stuck after 'successful' was never put right.
    out["finished"] = 0
    for table, flag, finish in (
        ("subscription_payments", "granted", None),
        ("invoice_payments", "settled", _settle_invoice_payment),
        ("booking_payments", "settled", _settle_booking_payment),
    ):
        try:
            res = (db.table(table).select("*").eq("status", "successful").eq(flag, False)
                   .gte("created_at", since).limit(200).execute())
        except Exception as e:  # noqa: BLE001 — a table not there yet
            log.info("[payments] %s finish sweep skipped: %s", table, e)
            continue
        for row in getattr(res, "data", None) or []:
            try:
                if finish is None:
                    rec = PAYMENTS.get(row["reference"]) or _sub_row_to_rec(row)
                    PAYMENTS.setdefault(row["reference"], rec)
                    _settle(rec, "successful")
                    out["finished"] += bool(rec.get("granted"))
                else:
                    finish(db, row, "successful")
                    out["finished"] += bool(row.get("settled"))
            except Exception as e:  # noqa: BLE001
                out["errors"] += 1
                log.warning("[payments] finishing %s %s failed: %s", table, row.get("reference"), e)

    try:
        invs = (db.table("invoice_payments").select("*").eq("status", "pending")
                .gte("created_at", since).limit(200).execute())
        for row in getattr(invs, "data", None) or []:
            try:
                if _settle_invoice_payment(db, row, _resolved(row, business_detail(row))) != "pending":
                    out["invoices"] += 1
            except Exception as e:  # noqa: BLE001
                out["errors"] += 1
                log.warning("[pay] sweep of %s failed: %s", row.get("reference"), e)
    except Exception as e:  # noqa: BLE001 — pre-0025: no table to sweep
        log.info("[pay] invoice sweep skipped: %s", e)

    try:
        stays = (db.table("booking_payments").select("*").eq("status", "pending")
                 .gte("created_at", since).limit(200).execute())
        for row in getattr(stays, "data", None) or []:
            try:
                detail = business_detail(row)
                # A card window closed without paying, or a prompt that never
                # reached Lenco: Lenco has never heard of the reference, and
                # after a while it is let go (_resolved), so it is not asked
                # about for two days.
                if _settle_booking_payment(db, row, _resolved(row, detail), detail) != "pending":
                    out["stays"] += 1
            except Exception as e:  # noqa: BLE001
                out["errors"] += 1
                log.warning("[pay] sweep of stay payment %s failed: %s", row.get("reference"), e)
    except Exception as e:  # noqa: BLE001 — pre-0035: no table to sweep
        log.info("[pay] stay sweep skipped: %s", e)
    return out


def _plan_email(to, subject, body, button):
    """A plan email in AI-BOS's own name, its button opening the app."""
    label, link = button
    url = f"{PUBLIC_APP_URL.rstrip('/')}{link}"
    return notify.send_email(to, subject, body, notify.aibos_email_html(body, (label, url), title="Your plan"))


def run_plan_renewals() -> dict:
    """Remind the owners whose plan was paid for a fixed period (by mobile
    money before the switch to cards, or by hand) to set up card payment, so
    it renews automatically from then on. A card plan renews by itself and is
    never reminded."""
    db = get_db()
    return billing_api.run_renewals(db, PLAN_PRICES, send_email=_plan_email,
                                    record=notify.record_notification,
                                    card_environment=paddle.environment())


@app.post("/payments/renewals")
def payments_renewals(x_cron_secret: Optional[str] = Header(default=None)):
    """Send the plan renewal reminders that are due.
    Cron-only; the API also runs it every hour by itself."""
    if not _secret_ok(os.environ.get("CRON_SECRET"), x_cron_secret):
        raise HTTPException(status_code=403, detail="Invalid cron secret")
    return run_plan_renewals()


# ── The hourly jobs, in one place (upgrade 15) ────────────────────────────────
# Plan renewals, wages on payday, payment reminders to guests. They ran only
# inside the API's own background loop, so on Render's free plan, which puts
# the API to sleep, they ran only while someone happened to be using AI-BOS.
# Now the same work is one function the loop calls hourly AND an address an
# outside timer can call (the daily Vercel cron, the keep-awake job with the
# CRON_SECRET, or any free cron service). Each job is safe to run again: a
# reminder is sent once per period, a wage is posted once, a guest is
# reminded once.

HOURLY: Dict[str, Any] = {"last_run": None, "last_result": None}
_HOURLY_LOCK = __import__("threading").Lock()


def run_hourly_jobs() -> Dict[str, Any]:
    if not _HOURLY_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": "already running"}
    try:
        from datetime import datetime, timezone
        out: Dict[str, Any] = {}
        db = get_db()
        for name, job in (
            ("renewals", run_plan_renewals),
            ("payday_wages", lambda: payroll_api.confirm_due_wages(db)),
            ("guest_reminders", lambda: __import__("guest_mail").send_due_reminders(db, public_url=PUBLIC_APP_URL)),
            ("payments", lambda: sweep_pending_payments(db)),
            # Normally sent on the minute by their own loop; this catches any
            # the API missed while it slept.
            ("schedule_reminders", lambda: schedule_reminders.send_due(db)),
            # Totals a failed rebuild left behind, counted again.
            ("stale_totals", lambda: nervous.rebuild_stale(db)),
            # Once a day: every owner's books held against every invoice,
            # payment, stay and payslip, and the owner told if one disagrees.
            ("books_check", lambda: _daily_books_check(db)),
            # Once a day: every Growth business's 13-week plan, and the owner
            # warned when the money is likely to go short within four weeks.
            ("cash_watch", lambda: cash_watch.daily(db, notify.record_notification)),
            # Once a month: what each business's forecast says before the month
            # happens, kept so the Forecast page's track record is earned.
            ("track_record", lambda: track_record.keep(db)),
            # Once a month, from 07:00 on the 1st: what AI-BOS did for each
            # owner in the month just gone, every line from their records.
            ("month_note", lambda: __import__("month_note").deliver(db)),
            # Once a week, from 07:00 on Monday, every plan: last week's money
            # in and out and one thing to do this week (weekly_note.py).
            ("weekly_note", lambda: __import__("weekly_note").deliver(db)),
            # Find clients' own directory of places, filled and renewed a
            # few towns at a time on a thread of its own, so a search reads
            # it instead of waiting on a busy public map server.
            ("find_clients_map", lambda: find_clients.start_harvest(get_db)),
            # Every few hours in the day: AI-BOS's workers look through each
            # Pro+ owner's books and put what they find on the "Needs you"
            # list, each waiting for the owner's yes (workers.py).
            ("workers", lambda: workers_api.run_all(db, notify.record_notification)),
        ):
            try:
                out[name] = job()
            except Exception as e:  # noqa: BLE001 — one job must not stop the rest
                log.warning("[hourly] %s crashed: %s", name, e)
                out[name] = {"error": str(e)[:200]}
        HOURLY["last_run"] = datetime.now(timezone.utc).isoformat()
        HOURLY["last_result"] = out
        return {"ok": True, **out}
    finally:
        _HOURLY_LOCK.release()


@app.post("/cron/hourly")
def cron_hourly(x_cron_secret: Optional[str] = Header(default=None)):
    """Run the hourly jobs now. Cron-only (CRON_SECRET), like sync-all."""
    if not _secret_ok(os.environ.get("CRON_SECRET"), x_cron_secret):
        raise HTTPException(status_code=403, detail="Invalid cron secret")
    return run_hourly_jobs()


@app.post("/payments/sweep")
def payments_sweep(x_cron_secret: Optional[str] = Header(default=None)):
    """Settle pending mobile money payments now. Cron-only, like sync-all."""
    if not _secret_ok(os.environ.get("CRON_SECRET"), x_cron_secret):
        raise HTTPException(status_code=403, detail="Invalid cron secret")
    return sweep_pending_payments(get_db())


@app.post("/cron/ai-check")
def cron_ai_check(x_cron_secret: Optional[str] = Header(default=None),
                  try_models: Optional[str] = Query(default=None, alias="try", max_length=400,
                                                    pattern=r"^[A-Za-z0-9._/:,-]*$")):
    """Which AI calls work, for the "AI check" workflow (ai_check.py). Cron-only,
    and in categories only, because that workflow's log is public. ?try=a,b
    probes other model ids on the same key."""
    if not _secret_ok(os.environ.get("CRON_SECRET"), x_cron_secret):
        raise HTTPException(status_code=403, detail="Invalid cron secret")
    import ai_check
    return ai_check.run([m for m in (try_models or "").split(",") if m][:8])


@app.on_event("startup")
def _start_paddle_setup() -> None:
    """Make sure Paddle has the plans, the webhook and the checkout token before
    the first customer asks (paddle.ensure_setup). Never blocks the boot."""
    paddle.start_setup_in_background()


@app.on_event("startup")
def _start_payments_sweeper() -> None:
    if PAYMENTS_SWEEP_SECONDS <= 0:
        return
    import threading

    def loop():
        last_renewals = 0.0
        while True:
            time.sleep(PAYMENTS_SWEEP_SECONDS)
            try:
                result = sweep_pending_payments(get_db())
                if result.get("subscriptions") or result.get("invoices") or result.get("errors"):
                    log.info("[payments] sweep: %s", result)
            except Exception as e:  # noqa: BLE001 — the loop must outlive any one failure
                log.warning("[payments] sweep crashed: %s", e)
            # Renewals, payday wages and guest reminders by the hour (see
            # run_hourly_jobs); each is sent or posted once, so running often
            # costs nothing and a restart never skips a day.
            if time.time() - last_renewals >= 3600:
                last_renewals = time.time()
                try:
                    run_hourly_jobs()
                except Exception as e:  # noqa: BLE001
                    log.warning("[hourly] run crashed: %s", e)

    threading.Thread(target=loop, name="payments-sweeper", daemon=True).start()


@app.on_event("startup")
def _start_schedule_reminders() -> None:
    """Schedule reminders go out on the minute they are due: the bell, the
    owner's phone and computer, email when no device got it."""
    schedule_reminders.start(get_db)


@app.post("/hospitality/sync-all")
def hospitality_sync_all(x_cron_secret: Optional[str] = Header(default=None)):
    """
    Nightly iCal pull across ALL tenants. Cron-only — must present CRON_SECRET,
    mirroring /notify/dispatch-briefs. Point a Vercel cron route at this.
    """
    if not _secret_ok(os.environ.get("CRON_SECRET"), x_cron_secret):
        raise HTTPException(status_code=403, detail="Invalid cron secret")
    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail="Persistence is not configured")
    return {"ok": True, **hospitality_api.sync_all_channels(db)}


class SimulateRequest(BaseModel):
    type: str
    value: float = 0.0
    count: Optional[int] = None
    monthly_salary: Optional[float] = None
    months: Optional[int] = None


#  ── The property's own website (public, token-scoped) ────────────────────────
# The token IS the capability, exactly as it is for the public iCal feed above.
# Everything under /public/stay/ is unauthenticated on purpose: dunslimapartments.com
# has no Supabase session and never will. Nothing here can read or write outside
# the one property its token belongs to, and nothing here can post revenue.


@app.post("/hospitality/properties/{property_id}/site-token")
def hospitality_mint_site_token(property_id: str,
                                      ctx: membership.Context = Depends(membership.require_owner)):
    """Mint or rotate the token the property's website uses. Owner only: it is a
    key to a public door, and rotating it cuts off whoever holds the old one."""
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        prop = hospitality_api.mint_site_token(db, ctx.tenant, property_id)
    except hospitality_api.SetupRequired as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True, "property": prop}


@app.delete("/hospitality/properties/{property_id}/site-token")
def hospitality_clear_site_token(property_id: str,
                                       ctx: membership.Context = Depends(membership.require_owner)):
    """Take the public site offline."""
    _require_hospitality(ctx.tenant)
    db = _require_db()
    try:
        prop = hospitality_api.clear_site_token(db, ctx.tenant, property_id)
    except hospitality_api.SetupRequired as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True, "property": prop}


@app.get("/public/stay/{site_token}/units")
def public_stay_units(site_token: str):
    """The rooms this site may show, with their rates. No ids, no guest data."""
    db = _require_db()
    try:
        return {"ok": True, **hospitality_api.public_units(db, site_token)}
    except hospitality_api.SetupRequired as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/public/stay/{site_token}/availability")
def public_stay_availability(site_token: str,
                                   unit_slug: str = Query(...),
                                   from_: str = Query(..., alias="from"),
                                   to: str = Query(...)):
    """Are these dates free? Same half-open rule as the write-time guard."""
    db = _require_db()
    try:
        return {"ok": True, **hospitality_api.public_availability(db, site_token, unit_slug, from_, to)}
    except hospitality_api.SetupRequired as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        # "Unknown site" is a 404; a bad date range is the caller's mistake.
        code = 404 if str(e) in ("Unknown site.", "That residence does not exist.") else 400
        raise HTTPException(status_code=code, detail=str(e))


@app.get("/public/stay/{site_token}/payments")
def public_stay_payments(site_token: str):
    """How a guest can pay online on this property's website, asked before
    they send the booking form, so the form only offers what is really there:
    which mobile money networks, and whether bank cards (Lenco's card window)
    are on. Says nothing about the account itself. All false means the site
    shows its own way to pay (account numbers to send money to)."""
    db = _require_db()
    try:
        prop = hospitality_api._site_for_token(db, site_token)
    except hospitality_api.SetupRequired as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    account = payment_accounts.for_owner(db, prop["user_id"])
    return {"ok": True,
            "networks": payments.networks_for(account, "ZMW"),
            "card": payments.card_options(account, "ZMW") is not None,
            "test_mode": bool(account is not None and account.environment == "sandbox")}


def _public_booking_answer(result: Dict[str, Any]) -> Dict[str, Any]:
    """owner_id and the full booking row are ours, not the internet's."""
    return {k: v for k, v in result.items() if k not in ("owner_id", "booking", "repeat")}


@app.post("/public/stay/{site_token}/booking-request")
def public_stay_booking_request(site_token: str, request: Request,
                                      body: Dict[str, Any] = Body(...)):
    """Take a booking request from the property's website.

    It lands as `pending`, which already blocks the dates in the double-booking
    guard, so the request holds the room while the owner looks at it. It is NOT
    confirmed and posts NO Sale: confirming in the dashboard is what books
    revenue, and that has to stay a decision a person makes.
    """
    db = _require_db()

    # Per-IP, because there is no user to count against. A real guest sends one
    # request and thinks about it; this only ever stops a script.
    #
    # Measured on Render, 2 Jan 2027. X-Forwarded-For arrives as "whatever the
    # caller sent, the real address, Cloudflare, Render". The first entry is
    # the caller's own choice, so rotating it would walk through this limit.
    # The last is one of Render's private addresses, so reading it gave every
    # guest one allowance to share. CF-Connecting-IP is the real address, and
    # Cloudflare refuses a request that brings its own (403, error 1000). That
    # holds on Render only: on another host a caller could simply send it.
    _forwarded = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    client_ip = ((_host_name() == "render" and request.headers.get("cf-connecting-ip", "").strip())
                 or (_forwarded[-1] if _forwarded
                     else (request.client.host if request.client else "unknown")))
    try:
        allowed, retry = rate_limit.check(f"ip:{client_ip}", "public_booking", 10, 3600)
    except Exception:  # noqa: BLE001 — never block a real guest on a limiter bug
        allowed, retry = True, 0
    if not allowed:
        raise HTTPException(status_code=429,
                            detail=f"Too many requests. Please wait about {retry}s and try again.",
                            headers={"Retry-After": str(retry)})

    # The site's honeypot field. A person never fills it in; a bot fills in
    # everything. Answer exactly as if it worked, and write nothing — telling a
    # bot it was caught only teaches it to stop filling the field in.
    if str(body.get("company_website") or "").strip():
        log.info("[hospitality] public booking request rejected as automated")
        return {"ok": True, "reference": str(body.get("reference") or "")[:40],
                "status": "pending"}

    try:
        result = hospitality_api.public_booking_request(db, site_token, body)
    except hospitality_api.DatesUnavailable as e:
        # The PUBLIC message, never str(e): the full one names the arrival and
        # departure of the guest who already holds the room, and this endpoint
        # answers anyone on the internet.
        raise HTTPException(status_code=409, detail=e.public_message)
    except hospitality_api.SetupRequired as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        code = 404 if str(e) in ("Unknown site.", "That residence does not exist.") else 400
        raise HTTPException(status_code=code, detail=str(e))

    # The same send arriving a second time (the browser's own retry). It gets the
    # answer its first copy got; the owner and the guest have been told already.
    if result.get("repeat"):
        emailed = ((result.get("booking") or {}).get("guest_emails") or {}).get("received")
        return {"ok": True, **_public_booking_answer(result), "guest_emailed": bool(emailed)}

    # Tell the owner, without delay. Best-effort in the same shape as the spine
    # bridge: a dead mail provider must never cost somebody the booking that
    # just came in.
    try:
        notify.booking_received(db, result.get("owner_id"), result)
    except Exception as e:  # noqa: BLE001
        log.warning("[hospitality] booking alert failed: %s", e)

    # And tell the guest, in the property's name. deliver() never raises, and
    # only a yes/no goes back to the website: the note can name the owner's setup.
    # When the business takes payments online, the email carries the same pay
    # link the website shows, so a guest who closed the page can still pay.
    booking_row = result.get("booking") or {}
    try:
        account = (payment_accounts.for_owner(db, result.get("owner_id"))
                   if result.get("pay_token") else None)
        if account is not None:
            currency = booking_row.get("currency") or "ZMW"
            if any(payments.networks_for(account, currency).values()):
                booking_row["_pay_url"] = f"{PUBLIC_APP_URL.rstrip('/')}/pay/stay/{result['pay_token']}"
                booking_row["_pay_card"] = payments.card_options(account, currency) is not None
    except Exception as e:  # noqa: BLE001 (the email goes either way)
        log.warning("[hospitality] pay link for the request email failed: %s", e)
    guest = guest_mail.deliver(db, result.get("owner_id"), booking_row, "received")

    return {"ok": True, **_public_booking_answer(result), "guest_emailed": bool(guest.get("sent"))}


# ── Notifications ───────────────────────────────────────────────────────────
# The durable half of "tell me whenever a booking is made". A row here does not
# depend on a mail key being set, which is why the promise rests on it.

# ── The AI chat's memory (migration 0034) ─────────────────────────────────────
# Each person's conversation, per business, so the chat shows it again on any
# device and the AI answers "and last month?" in the context of what came
# before. Scoped by who is typing (ctx.actor) and the business they are in.

class ChatHistoryAppend(BaseModel):
    messages: List[Dict[str, Any]] = []


@app.get("/chat/history")
def chat_history_load(limit: int = Query(80),
                      ctx: membership.Context = Depends(membership.require_context)):
    return chat_history.load(_require_db(), ctx.actor, ctx.business_id, limit)


@app.post("/chat/history")
def chat_history_append(body: ChatHistoryAppend,
                        ctx: membership.Context = Depends(membership.require_context)):
    return chat_history.append(_require_db(), ctx.actor, ctx.business_id, body.messages)


@app.delete("/chat/history")
def chat_history_clear(ctx: membership.Context = Depends(membership.require_context)):
    return chat_history.clear(_require_db(), ctx.actor, ctx.business_id)


# ── Notifications on the phone (upgrade 10, migration 0036) ──────────────────
# Everything that lands in the bell also reaches the owner's phone, if they
# turned it on in that browser. The signing key needs no setup (see webpush).

class PushSubscription(BaseModel):
    endpoint: str
    keys: Dict[str, str] = {}


@app.get("/push/key")
def push_key():
    """The key a browser needs to sign up for notifications, and whether this
    deployment can send them at all (`apns`: to the iPhone app too)."""
    return {"ok": True, "configured": webpush.configured(), "key": webpush.public_key(),
            "apns": apns.configured()}


@app.post("/push/subscribe")
def push_subscribe(body: PushSubscription, request: Request,
                   ctx: membership.Context = Depends(membership.require_context)):
    """Remember this browser so notifications can reach it."""
    try:
        return webpush.subscribe(_require_db(), ctx.actor, body.endpoint,
                                 body.keys.get("p256dh", ""), body.keys.get("auth", ""),
                                 request.headers.get("user-agent", ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001 — pre-0036
        if missing_schema(e):
            raise HTTPException(status_code=503, detail=(
                "Notifications on the phone need migration 0036. Run "
                "supabase/migrations/0036_push_subscriptions.sql in the Supabase SQL editor."))
        raise


@app.delete("/push/subscribe")
def push_unsubscribe(body: PushSubscription,
                     ctx: membership.Context = Depends(membership.require_context)):
    """Stop notifications reaching this browser."""
    try:
        return webpush.unsubscribe(_require_db(), ctx.actor, body.endpoint)
    except Exception as e:  # noqa: BLE001
        if missing_schema(e):
            return {"ok": True}
        raise


class ApnsToken(BaseModel):
    token: str


@app.post("/push/apns")
def push_apns_subscribe(body: ApnsToken, request: Request,
                        ctx: membership.Context = Depends(membership.require_context)):
    """Remember this iPhone (the AI-BOS app hands over its Apple push token) so
    alerts reach its lock screen. The app's web view has no web push."""
    try:
        return apns.subscribe(_require_db(), ctx.actor, body.token,
                              request.headers.get("user-agent", ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001 — pre-0036
        if missing_schema(e):
            raise HTTPException(status_code=503, detail=(
                "Notifications on the phone need migration 0036. Run "
                "supabase/migrations/0036_push_subscriptions.sql in the Supabase SQL editor."))
        raise


@app.delete("/push/apns")
def push_apns_unsubscribe(body: ApnsToken,
                          ctx: membership.Context = Depends(membership.require_context)):
    """Stop alerts reaching this iPhone."""
    try:
        return apns.unsubscribe(_require_db(), ctx.actor, body.token)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        if missing_schema(e):
            return {"ok": True}
        raise


@app.get("/push/devices")
def push_devices(ctx: membership.Context = Depends(membership.require_context)):
    """Which phones and computers this person turned notifications on in, in
    plain words, so the Schedule can say where a reminder will arrive."""
    try:
        return {"ok": True, "devices": webpush.devices(_require_db(), ctx.actor)}
    except Exception as e:  # noqa: BLE001: pre-0036, nobody has signed up yet
        if missing_schema(e):
            return {"ok": True, "devices": []}
        raise


@app.post("/push/test")
def push_test(ctx: membership.Context = Depends(membership.require_context)):
    """Send a notification to this person's own devices, so they can see it work.

    It carries their own numbers and what is next on the schedule
    (notify.snapshot), so the first notification an owner sees is worth having.
    Cash and sales only for an owner or accountant: a phone can show them on
    its lock screen. A placeholder only when there is nothing real to say."""
    db = _require_db()
    snap = None
    try:
        snap = notify.snapshot(db, ctx.tenant, ctx.business_id,
                               with_money=ctx.role in ("owner", "accountant"))
    except Exception as e:  # noqa: BLE001: the test must still arrive
        log.warning("[push] snapshot for %s failed: %s", ctx.tenant, e)
    title, body = snap or ("Notifications are on",
                           "This is how a booking or a payment will reach you.")
    out = webpush.send_to_user(db, ctx.actor, title, body, "/dashboard", wait=True,
                               extra={"tag": "aibos-snapshot"})
    return {"ok": True, "title": title, "body": body, **out}


class Announcement(BaseModel):
    title: str
    body: str = ""
    link: str = "/dashboard"
    # Names the announcement so nobody is told the same thing twice, even if
    # the send is retried. Defaults to the title.
    key: str = ""
    dry_run: bool = False


@app.post("/admin/announce")
def admin_announce(req: Announcement, user_id: str = Depends(require_user)):
    """Tell every AI-BOS account something once: a row in their bell and a
    notification on every device that has them on.

    Only an AI-BOS administrator, which means an allowlisted address that
    Google has proven the account owns (membership.is_admin), never an email
    string on a row anyone could edit. `dry_run` answers who would get it.
    """
    db = _require_db()
    if not membership.is_admin(db, user_id):
        raise HTTPException(status_code=403, detail="Only an AI-BOS administrator can send this.")
    try:
        return {"ok": True, **notify.broadcast(db, req.title, req.body, req.link,
                                               req.key, dry_run=req.dry_run)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class CardReminder(BaseModel):
    # Names the send so nobody is reminded twice by it. Defaults to today's date.
    key: str = ""
    dry_run: bool = False


@app.post("/admin/card-reminder")
def admin_card_reminder(req: CardReminder, user_id: str = Depends(require_user)):
    """Ask every account on a paid plan that a card is not paying for to put it
    on a card (plans are card only since 25 September 2026): the bell, their
    phone or computer, and an email with a "Set up card payment" button.

    Only an AI-BOS administrator (membership.is_admin). `dry_run` answers who
    would get it and shows the message, sending nothing."""
    db = _require_db()
    if not membership.is_admin(db, user_id):
        raise HTTPException(status_code=403, detail="Only an AI-BOS administrator can send this.")
    import webpush

    def _push(db_, uid, title, body, link):
        return int((webpush.send_to_user(db_, uid, title, body, link, wait=True,
                                         extra={"tag": "card-reminder"}) or {}).get("sent") or 0)

    return {"ok": True, **billing_api.card_drive(db, PLAN_PRICES, send_email=_plan_email, push=_push,
                                                 key=req.key, dry_run=req.dry_run,
                                                 card_environment=paddle.environment())}


class PlanGift(BaseModel):
    target_user_id: str
    plan: str = "growth"
    months: int = 1
    # Who the welcome screen greets, as the owner would say it ("Mr Ryan Banda").
    name: str
    business: str = ""
    # Why it was given ("Referral: brought Cookies & Coffee"). The admin
    # history keeps it; the owner never sees it.
    note: str = ""


@app.post("/admin/gift-plan")
def admin_gift_plan(req: PlanGift, user_id: str = Depends(require_user)):
    """Give an account a paid plan free for a few months (gifts.py): it ends on
    its own, nobody is asked to pay for it, and the owner is welcomed by name.
    A gift still running gets the months on its end. The admin page's Gift a
    plan card calls this, once more for the owner who referred the account.

    Only an AI-BOS administrator (membership.is_admin)."""
    db = _require_db()
    if not membership.is_admin(db, user_id):
        raise HTTPException(status_code=403, detail="Only an AI-BOS administrator can give a plan.")
    import gifts
    try:
        out = gifts.grant(db, req.target_user_id, req.plan, req.months, req.name, req.business,
                          granted_by=f"admin:{user_id}", note=req.note)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        import webpush
        webpush.send_to_user(db, req.target_user_id, out["title"], out["body"], "/dashboard",
                             extra={"tag": "plan-gift"})
    except Exception as e:  # noqa: BLE001 — the bell and the welcome screen still have it
        log.info("[gifts] push skipped: %s", e)
    return out


@app.get("/notifications")
def list_notifications(unread_only: bool = Query(False), limit: int = Query(50),
                             ctx: membership.Context = Depends(membership.require_context)):
    db = _require_db()
    try:
        q = (db.table("notifications").select("*")
             .eq("user_id", ctx.tenant).order("created_at", desc=True)
             .limit(max(1, min(int(limit), 200))))
        if unread_only:
            q = q.is_("read_at", "null")
        res = q.execute()
        rows = getattr(res, "data", None) or []
    except Exception as e:  # noqa: BLE001 — a bell that errors is worse than a quiet one
        log.warning("[notify] feed read failed for %s: %s", ctx.tenant, e)
        return {"ok": True, "notifications": [], "unread": 0, "note": str(e)[:200]}
    return {"ok": True, "notifications": rows,
            "unread": sum(1 for r in rows if not r.get("read_at"))}


@app.post("/notifications/{notification_id}/read")
def mark_notification_read(notification_id: str,
                                 ctx: membership.Context = Depends(membership.require_context)):
    db = _require_db()
    from datetime import datetime, timezone
    (db.table("notifications").update({"read_at": datetime.now(timezone.utc).isoformat()})
     .eq("id", notification_id).eq("user_id", ctx.tenant).execute())
    return {"ok": True}


@app.post("/notifications/read-all")
def mark_all_notifications_read(ctx: membership.Context = Depends(membership.require_context)):
    db = _require_db()
    from datetime import datetime, timezone
    (db.table("notifications").update({"read_at": datetime.now(timezone.utc).isoformat()})
     .eq("user_id", ctx.tenant).is_("read_at", "null").execute())
    return {"ok": True}


@app.post("/simulate")
def post_simulate(req: SimulateRequest, ctx: membership.Context = Depends(membership.require_context)):
    """What-if against a COPY of the twin — never touches production (Initiative 12).
    The business being looked at: this read the caller's default books, so a
    what-if on a second business was run against the first one's numbers."""
    db = _require_db()
    state = twin.get_state(db, ctx.tenant, ctx.business_id)
    scenario = {k: v for k, v in req.dict().items() if v is not None}
    return simulation.simulate(state, scenario)


# ── Tidy up test and mistaken entries (upgrade 16) ────────────────────────────

class TidyRequest(BaseModel):
    kinds: List[str] = []


@app.get("/cleanup")
def cleanup_candidates(ctx: membership.Context = Depends(membership.require_owner)):
    """What can be tidied away: K0 records, invoices and bookings whose money is
    all undone, payroll runs with no wage standing. Owner only."""
    import cleanup
    return {"ok": True, **cleanup.find(_require_db(), ctx.tenant, ctx.business_id)}


@app.post("/cleanup")
def cleanup_apply(body: TidyRequest, ctx: membership.Context = Depends(membership.require_owner)):
    """Clear the kinds the owner picked. Nothing that still carries money goes."""
    import cleanup
    return {"ok": True, "done": cleanup.tidy(_require_db(), ctx.tenant, ctx.business_id, body.kinds)}


_BOOKS_CHECKED: Dict[str, Any] = {"day": None}


def _daily_books_check(db) -> Dict[str, Any]:
    """The books check for every owner, once a UTC day (the hourly jobs call it)."""
    from datetime import datetime as _dt, timezone as _tz
    today = _dt.now(_tz.utc).date().isoformat()
    if _BOOKS_CHECKED["day"] == today:
        return {"skipped": "already checked today"}
    _BOOKS_CHECKED["day"] = today
    return books_check.daily(db, notify.record_notification)


@app.get("/books/check")
def books_check_route(ctx: membership.Context = Depends(membership.require_context)):
    """Every money record held against the books, to the ngwee: invoices,
    mobile money payments, stays, payslips and the totals on screen. Owner and
    accountant. Totals that fell behind their entries are counted again;
    everything else is reported, never changed."""
    if ctx.role not in ("owner", "accountant"):
        raise HTTPException(status_code=403, detail="Only the owner or the accountant can check the books.")
    return {"ok": True, "check": books_check.check(_require_db(), ctx.tenant, heal=True)}


@app.get("/twin/cash-by-method")
def twin_cash_by_method(ctx: membership.Context = Depends(membership.require_context)):
    """The cash figure split into cash, mobile money and bank (upgrade 9), from
    how each confirmed record says it was paid. Adds up to the twin's cash."""
    db = _require_db()
    state = twin.get_state(db, ctx.tenant, ctx.business_id)
    events = nervous.list_events(db, ctx.tenant, status="confirmed", limit=100000,
                                 business_id=twin._books_for(db, ctx.tenant, ctx.business_id))
    split = twin.cash_by_method(events, state.get("opening_cash") or 0.0)
    return {"ok": True, **split, "cash": round(float(state.get("cash") or 0.0), 2)}


# ── The money views (books_views.py): every money figure from one read ───────

def _sees_money(ctx: "membership.Context") -> None:
    """The money pages are the owner's and the accountant's, as on screen."""
    if ctx.role not in ("owner", "accountant"):
        raise HTTPException(status_code=403, detail="Only the owner or the accountant can see the money.")


def _money_books(db, ctx: "membership.Context") -> Dict[str, Any]:
    """One business's money, read once: the twin's state and every confirmed
    entry behind it. When the stored money figure has fallen behind its
    entries it is counted again here, so every figure in the reply agrees."""
    biz = twin._books_for(db, ctx.tenant, ctx.business_id)
    state = twin.get_state(db, ctx.tenant, biz)
    events = nervous.list_events(db, ctx.tenant, status="confirmed", limit=200000, business_id=biz)
    split = twin.cash_by_method(events, state.get("opening_cash") or 0.0)
    if abs(split["total"] - float(state.get("cash") or 0.0)) >= 0.005:
        logger.warning("[books] money figure for %s was behind its entries (%.2f, entries say %.2f): "
                       "counting it again", ctx.tenant, float(state.get("cash") or 0.0), split["total"])
        state = twin.rebuild(db, ctx.tenant, biz)
    return {"biz": biz, "state": state, "events": events, "split": split}


@app.get("/books/money")
def books_money(days: int = Query(30, ge=1, le=400), tz: int = Query(0, ge=-840, le=840),
                ctx: membership.Context = Depends(membership.require_context)):
    """The money right now and everything said about it, from one read of the
    confirmed entries: where it sits, the line of the last `days` days on the
    owner's calendar (`tz` minutes from UTC), money in and out each month, how
    long it lasts, and what is still waiting for the owner (in no figure yet)."""
    _sees_money(ctx)
    db = _require_db()
    books = _money_books(db, ctx)
    split = books["split"]
    pending = nervous.list_events(db, ctx.tenant, status="pending", limit=20000, business_id=books["biz"])
    months = books_views.cash_months(books["events"])
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    local_now = _dt.now(_tz.utc) + _td(minutes=tz)
    return {
        "ok": True,
        "cash": split["total"],
        "opening": split["opening"],
        "split": split,
        "line": books_views.money_line(books["events"], split["total"], days, tz),
        "months": months,
        "lasts": books_views.how_long(split["total"], months, local_now.strftime("%Y-%m")),
        "waiting": books_views.waiting(pending),
        "entries": len(books["events"]),
    }


@app.get("/books/how-paid")
def books_how_paid(how: str = Query(...), ctx: membership.Context = Depends(membership.require_context)):
    """The entries behind one "Where it is" figure (cash, mobile_money, bank or
    unsaid), newest first, each with what it adds to that figure. They add up
    to the figure exactly; `figure` is the figure itself, to hold them against."""
    _sees_money(ctx)
    if how not in books_views.HOW:
        raise HTTPException(status_code=400, detail="Ask for cash, mobile_money, bank or unsaid.")
    books = _money_books(_require_db(), ctx)
    return {"ok": True, **books_views.how_paid(books["events"], how), "figure": books["split"][how]}


class SayHow(BaseModel):
    how: Optional[str] = None            # cash | mobile_money | bank | card
    from_: Optional[str] = Field(None, alias="from")
    to: Optional[str] = None


@app.post("/books/how-paid/{event_id}")
def books_say_how(event_id: str, body: SayHow, ctx: membership.Context = Depends(membership.require_owner)):
    """Say how an entry's money moved: cash, mobile money, bank or card; for
    money moved between places, where it came from and where it went. The
    owner's, like every change to a confirmed entry. Saved as a correction, so
    the entry's history shows what was changed and by whom."""
    db = _require_db()
    try:
        ev = nervous._get_event(db, ctx.tenant, event_id)
    except nervous.PipelineError:
        raise HTTPException(status_code=404, detail="That entry is not in your books.")
    if ev.get("status") == "void":
        raise HTTPException(status_code=400, detail="That entry was removed from your books.")
    if ev.get("event_type") == "Transfer":
        sides = {"from": body.from_, "to": body.to}
        if any(v is None or twin.method_bucket(v) == "unsaid" for v in sides.values()):
            raise HTTPException(status_code=400, detail="Say where the money came from and where it went: cash, mobile money or bank.")
        if twin.method_bucket(sides["from"]) == twin.method_bucket(sides["to"]):
            raise HTTPException(status_code=400, detail="The money has to come from one place and go to another.")
        patch = {"from": twin.method_key(sides["from"]), "to": twin.method_key(sides["to"])}
    else:
        how = twin.method_key(body.how)
        if how not in books_views.SAY_HOW:
            raise HTTPException(status_code=400, detail="Choose cash, mobile money, bank or card.")
        if not twin.cash_direction(ev.get("event_type"), ev.get("payload") or {}):
            raise HTTPException(status_code=400, detail=(
                "No money moved on this entry: a sale or purchase on credit is money owed. "
                "Record the payment when it is made and say how then."))
        patch = {"payment_method": how}
    try:
        saved = nervous.correct(db, ctx.tenant, event_id, {"payload": patch},
                                actor_role=ctx.role, actor_id=ctx.actor)
    except nervous.PipelineError as e:
        raise HTTPException(status_code=400, detail=str(e))
    books = _money_books(db, ctx)
    return {"ok": True, "event": saved, "split": books["split"]}


@app.get("/books/money-out")
def books_money_out(start: Optional[str] = Query(None), end: Optional[str] = Query(None),
                    ctx: membership.Context = Depends(membership.require_context)):
    """Where the money went between `start` (included) and `end` (left out),
    ISO timestamps; everything when they are left out. Confirmed entries only,
    every one of them, by what each was for."""
    _sees_money(ctx)
    books = _money_books(_require_db(), ctx)
    return {"ok": True, **books_views.money_out(books["events"], _period_bound(start), _period_bound(end))}


def _period_bound(value: Optional[str]):
    """One end of a period asked for in a query, or None for no limit."""
    if not value:
        return None
    parsed = books_views._parse(value)
    if parsed is None:
        raise HTTPException(status_code=400, detail="start and end must be dates, like 2026-10-01T00:00:00Z.")
    return parsed


@app.get("/books/vat")
def books_vat(start: Optional[str] = Query(None), end: Optional[str] = Query(None),
              ctx: membership.Context = Depends(membership.require_context)):
    """The VAT on what was bought between `start` (included) and `end` (left
    out): what the business can claim, because a ZRA Smart Invoice backs it,
    and what it bought without one. Confirmed entries only, every one of them
    (books_views.vat_claim)."""
    _sees_money(ctx)
    books = _money_books(_require_db(), ctx)
    return {"ok": True, **books_views.vat_claim(books["events"], _period_bound(start), _period_bound(end))}


class AttachSmartInvoice(BaseModel):
    qr: str = Field(..., max_length=2000)    # the QR code's text, as the scanner read it
    vat: Optional[float] = None               # the VAT printed on the invoice (ZRA's QR has none)


@app.post("/books/vat/{event_id}/smart-invoice")
def books_attach_smart_invoice(event_id: str, body: AttachSmartInvoice,
                               ctx: membership.Context = Depends(membership.require_owner)):
    """Attach a ZRA Smart Invoice to a purchase already in the books, so its
    VAT becomes VAT the business can claim without recording the purchase
    twice: a supplier's Smart Invoice often comes after the purchase was
    recorded. The QR code is read as on the Record page (ingestion.parse_qr);
    what it is refused for is books_views.smart_invoice_patch. The owner's,
    like every change to a confirmed entry, and saved as a correction, so the
    entry's history shows what was changed and by whom."""
    db = _require_db()
    try:
        ev = nervous._get_event(db, ctx.tenant, event_id)
    except nervous.PipelineError:
        raise HTTPException(status_code=404, detail="That entry is not in your books.")
    read = ingestion.parse_qr(body.qr)["payload"]
    biz = ev.get("business_id") or twin._books_for(db, ctx.tenant, ctx.business_id)
    others = nervous.list_events(db, ctx.tenant, limit=200000, business_id=biz,
                                 event_types=books_views.PURCHASES + ("Refund",))
    try:
        patch = books_views.smart_invoice_patch(ev, read, body.vat, others)
        saved = nervous.correct(db, ctx.tenant, event_id, {"payload": patch},
                                actor_role=ctx.role, actor_id=ctx.actor)
    except (ValueError, nervous.PipelineError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "event": saved}


@app.get("/books/costs")
def books_costs(tz: int = Query(0, ge=-840, le=840),
                ctx: membership.Context = Depends(membership.require_context)):
    """What a month costs whatever is sold and what grows with sales, from the
    recorded entries (books_views.cost_split), for the breakeven."""
    _sees_money(ctx)
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    db = _require_db()
    biz = twin._books_for(db, ctx.tenant, ctx.business_id)
    events = nervous.list_events(db, ctx.tenant, status="confirmed", limit=200000, business_id=biz)
    month = (_dt.now(_tz.utc) + _td(minutes=tz)).strftime("%Y-%m")
    return {"ok": True, "costs": books_views.cost_split(events, month)}


@app.get("/twin/financials")
def twin_financials(ctx: membership.Context = Depends(membership.require_context)):
    """
    Backward-compat bridge (Roadmap 1.6 / Initiative 9): run the EXISTING Engine 1
    over the Digital Twin's monthly[] — proving the legacy engine reasons against
    events with zero change to engine.py. Returns the same analysis shape the
    upload path produces, so the frontend can consume the twin like any upload.
    """
    db = _require_db()
    state = twin.get_state(db, ctx.tenant, ctx.business_id)
    monthly_rows = twin.monthly_rows_for_engine1(state)
    analysis = run_engine1(monthly_rows)
    return {
        "ok": True,
        "engine": "engine1",
        "source": "digital_twin",
        "monthly": [{"Month": m["month"], "Revenue": m["revenue"], "Costs": m["costs"]}
                    for m in state.get("monthly", [])],
        "kpi": {
            "totalRevenue": state.get("total_revenue", 0),
            "totalCosts": state.get("total_costs", 0),
            "totalProfit": state.get("total_profit", 0),
            "avgMargin": state.get("avg_margin", 0),
        },
        "health": {
            "score": state.get("health_score", 0),
            "label": state.get("health_label", "No Data"),
        },
        "analysis": analysis,
        "currencySymbol": "K" if state.get("currency") == "ZMW" else state.get("currency", "K"),
    }


# ── Find clients (Growth, 5 Nov 2026; migration 0045) ─────────────────────────
# The routes live in find_clients_routes.py, the work in find_clients.py.
app.include_router(find_clients_routes.router)

# ── The live guide (27 Nov 2026) ──────────────────────────────────────────────
# Talk out loud with AI-BOS while it reads the screen and points: the routes in
# live_guide_routes.py, the token, limits and costs in live_guide.py.
import live_guide_routes  # noqa: E402
app.include_router(live_guide_routes.router)

# ── Owners review AI-BOS (20 Nov 2026; migration 0048) ─────────────────────────
# The review centre, the website's reviews and the ask: all in reviews.py.
import reviews as reviews_api  # noqa: E402

app.include_router(reviews_api.router)
