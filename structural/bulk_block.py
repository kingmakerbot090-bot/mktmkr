"""
structural/bulk_block.py — bulk & block deals ingestion (Phase 2).

NSE publishes rolling archive CSVs of bulk and block deals (bhavcopy-style,
cookie-gated). Columns: Date, Symbol, Security Name, Client Name, Buy/Sell,
Quantity Traded, Trade Price. Who transacted, which side, how much — the
transaction-level counterpart to the quarterly shareholding picture.

deal_type encodes both venue and side: BULK_BUY / BULK_SELL / BLOCK_BUY /
BLOCK_SELL. Deduped on (symbol, date, deal_type, client, qty, price).
"""

from __future__ import annotations

import io
import re
from datetime import datetime, timezone

import pandas as pd

import db
from bhavcopy import _new_session

_BULK_URL = "https://nsearchives.nseindia.com/content/equities/bulk.csv"
_BLOCK_URL = "https://nsearchives.nseindia.com/content/equities/block.csv"
_MONTHS = {m.upper(): f"{i:02d}" for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _iso_date(s: str) -> str | None:
    """'06-JUL-2026' -> '2026-07-06'."""
    m = re.match(r"(\d{1,2})-([A-Za-z]{3})-(\d{4})", str(s).strip())
    if not m:
        return None
    mon = _MONTHS.get(m.group(2).upper())
    return f"{m.group(3)}-{mon}-{int(m.group(1)):02d}" if mon else None


def _parse_deals(text: str, venue: str) -> list[dict]:
    df = pd.read_csv(io.StringIO(text))
    df.columns = [c.strip() for c in df.columns]
    col = {c.lower(): c for c in df.columns}
    sym_c = col.get("symbol")
    if sym_c is None:
        return []
    now = int(datetime.now(timezone.utc).timestamp())
    date_c = col.get("date")
    client_c = col.get("client name")
    side_c = col.get("buy/sell")
    qty_c = col.get("quantity traded")
    price_c = next((col[k] for k in col if k.startswith("trade price")), None)

    out = []
    for _, r in df.iterrows():
        sym = str(r.get(sym_c, "")).strip()
        if not sym or sym.upper() == "NO RECORDS" or sym == "nan":
            continue
        side = str(r.get(side_c, "")).strip().upper() if side_c else ""
        side = "BUY" if side.startswith("B") else "SELL" if side.startswith("S") else "NA"
        out.append({
            "symbol": sym.upper(),
            "deal_date": _iso_date(r.get(date_c)) if date_c else None,
            "deal_type": f"{venue}_{side}",
            "client_name": str(r.get(client_c, "")).strip() if client_c else None,
            "qty": int(pd.to_numeric(r.get(qty_c), errors="coerce"))
                   if qty_c and pd.notna(pd.to_numeric(r.get(qty_c), errors="coerce")) else None,
            "price": float(pd.to_numeric(r.get(price_c), errors="coerce"))
                     if price_c and pd.notna(pd.to_numeric(r.get(price_c), errors="coerce")) else None,
            "source": f"nse-{venue.lower()}", "fetched_ts": now,
        })
    return out


def fetch_deals(session=None) -> list[dict]:
    sess = session or _new_session()
    rows = []
    for url, venue in ((_BULK_URL, "BULK"), (_BLOCK_URL, "BLOCK")):
        try:
            resp = sess.get(url, timeout=20)
            resp.raise_for_status()
            rows += _parse_deals(resp.text, venue)
        except Exception as exc:  # noqa: BLE001
            print(f"[deals] {venue} fetch failed: {type(exc).__name__} {str(exc)[:60]}")
    return rows


def ingest_deals(conn=None) -> dict:
    """Fetch bulk + block deals, upsert (deduped). Returns summary."""
    summary = {"seen": 0, "new": 0}
    with db._maybe_conn(conn) as c:
        db.init_db(c)
        rows = fetch_deals()
        summary["seen"] = len(rows)
        for r in rows:
            if db.insert_deal(r, c):
                summary["new"] += 1
    print(f"[deals] {summary['seen']} deals seen -> {summary['new']} new rows")
    return summary


if __name__ == "__main__":
    ingest_deals()
