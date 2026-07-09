"""
structural/corp_actions.py — corporate events ingestion (Phase 2).

Two NSE JSON feeds, one table (corp_events):
  - corporate-announcements  -> PREF_ALLOTMENT / WARRANTS / RESULTS / ORDER_WIN /
                                NAME_CHANGE / OTHER  (keyword classification, crude)
  - corporates-corporateActions -> BONUS_SPLIT (splits/bonus) etc.

corp_events is the shared store: the catalyst gate's announcement leg (later)
READS from this table — one ingestion, two consumers. Scrapers write; signals
read. Classification is deliberately keyword-only (no NLP), per spec.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

import db
from bhavcopy import _new_session

SOURCE_ANN = "nse-announce"
SOURCE_CA = "nse-corpaction"
_ANN_URL = "https://www.nseindia.com/api/corporate-announcements?index=equities"
_CA_URL = "https://www.nseindia.com/api/corporates-corporateActions?index=equities"
_ANN_REFERER = "https://www.nseindia.com/companies-listing/corporate-filings-announcements"

# keyword -> category, checked in this order (first match wins). Crude by design.
_RULES = [
    ("PREF_ALLOTMENT", ("preferential",)),
    ("WARRANTS", ("warrant",)),
    ("BONUS_SPLIT", ("bonus", "stock split", "sub-division", "sub division",
                     "split of", "face value")),
    ("NAME_CHANGE", ("change of name", "change in name", "name change")),
    ("ORDER_WIN", ("order", "contract", "awarded", "letter of intent",
                   "work order", "bags ", "wins ", "secures ")),
    ("RESULTS", ("financial result", "quarterly result", "unaudited",
                 "audited financial", "board meeting")),
]

_MONTHS = {m: f"{i:02d}" for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def classify(text: str) -> str:
    """Keyword-classify an event headline into a category. Pure. OTHER default."""
    t = (text or "").lower()
    for category, keys in _RULES:
        if any(k in t for k in keys):
            return category
    return "OTHER"


def _classify_announcement(desc: str, body: str | None) -> str:
    """Classify an announcement on NSE's clean subject line, not the noisy body
    (which mislabels via stray 'order'/'contract' words). Only the specific
    preferential/warrant flags — which the subject 'Allotment of Securities'
    hides — consult the body."""
    cat = classify(desc)
    if cat == "OTHER" and "allot" in (desc or "").lower():
        b = (body or "").lower()
        if "preferential" in b:
            return "PREF_ALLOTMENT"
        if "warrant" in b:
            return "WARRANTS"
    return cat


def _iso_date(s: str) -> str | None:
    """'06-Jul-2026 18:40:04' or '06-JUL-2026' -> '2026-07-06'."""
    if not s:
        return None
    m = re.match(r"(\d{1,2})[- ]([A-Za-z]{3})[- ](\d{4})", s.strip())
    if not m:
        return None
    mon = _MONTHS.get(m.group(2).lower())
    return f"{m.group(3)}-{mon}-{int(m.group(1)):02d}" if mon else None


def fetch_announcements(session=None, days: int = 14) -> list[dict]:
    """Recent corporate announcements. ``days`` widens the window past the
    default ~20-latest feed so real PREF_ALLOTMENT/WARRANTS events surface."""
    from datetime import timedelta
    sess = session or _new_session()
    sess.get(_ANN_REFERER, timeout=15)
    url = _ANN_URL
    if days:
        to = datetime.now()
        frm = to - timedelta(days=days)
        url += f"&from_date={frm.strftime('%d-%m-%Y')}&to_date={to.strftime('%d-%m-%Y')}"
    data = sess.get(url, timeout=25).json()
    now = int(datetime.now(timezone.utc).timestamp())
    out = []
    for a in data:
        sym = a.get("symbol")
        if not sym:
            continue
        desc = a.get("desc") or ""
        headline = desc or (a.get("attchmntText") or "")[:120]
        out.append({
            "symbol": sym.upper(), "event_date": _iso_date(a.get("an_dt")),
            "category": _classify_announcement(desc, a.get("attchmntText")),
            "headline": headline,
            "url": a.get("attchmntFile"), "source": SOURCE_ANN, "fetched_ts": now,
        })
    return out


def fetch_corp_actions(session=None) -> list[dict]:
    sess = session or _new_session()
    data = sess.get(_CA_URL, timeout=20).json()
    now = int(datetime.now(timezone.utc).timestamp())
    out = []
    for a in data:
        sym = a.get("symbol")
        if not sym:
            continue
        subject = a.get("subject") or ""
        out.append({
            "symbol": sym.upper(), "event_date": _iso_date(a.get("exDate")),
            "category": classify(subject), "headline": subject,
            "url": None, "source": SOURCE_CA, "fetched_ts": now,
        })
    return out


def ingest_corp_events(conn=None) -> dict:
    """Fetch both feeds, upsert (deduped) into corp_events. Returns summary."""
    summary = {"announcements": 0, "actions": 0, "new": 0, "failed": []}
    with db._maybe_conn(conn) as c:
        db.init_db(c)
        sess = _new_session()
        for name, fetch in (("announcements", fetch_announcements),
                            ("actions", fetch_corp_actions)):
            try:
                rows = fetch(sess)
                summary[name] = len(rows)
                for r in rows:
                    if db.insert_corp_event(r, c):
                        summary["new"] += 1
            except Exception as exc:  # noqa: BLE001
                summary["failed"].append(f"{name}: {type(exc).__name__} {str(exc)[:60]}")
    print(f"[corp_events] announcements {summary['announcements']} + actions "
          f"{summary['actions']} -> {summary['new']} new rows"
          + (f" | FAILED {summary['failed']}" if summary["failed"] else ""))
    return summary


if __name__ == "__main__":
    ingest_corp_events()
