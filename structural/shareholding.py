"""
structural/shareholding.py — quarterly shareholding ingestion (Phase 1).

Primary source: screener.in company page, whose shareholding table exposes
promoter / FII / DII / public % AND the No. of Shareholders across ~13 quarters
in ONE request — so a single fetch backfills the trend the operability signal
needs. NSE is the intended fallback for pledge / free-float gaps (screener's
base table omits pledge); left as a hook.

The parse is deliberately behind one interface (`fetch_shareholding`) so the
store — and the analysis code that later reads it — never knows which source
filled the row. Scrapers write tables; signals read tables.

Public API:
    fetch_shareholding(symbol, session=None) -> list[dict]   # per-quarter rows
    ingest_universe(symbols, conn=None, pause=..) -> dict     # upsert + summary
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone

import requests

import db

SOURCE = "screener"
_BASE = "https://www.screener.in/company/{sym}/{variant}"
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) mktmkr-structural/0.1"}

# screener row label -> our field. Labels carry a trailing "&nbsp;+" expander.
_ROW_MAP = {
    "promoters": "promoter_pct",
    "fiis": "fii_pct",
    "diis": "dii_pct",
    "public": "public_pct",
    "no. of shareholders": "n_public_shareholders",
}
_MONTH = {"Mar": "03", "Jun": "06", "Sep": "09", "Dec": "12"}


def _quarter_tag(label: str) -> str | None:
    """'Mar 2026' -> '2026-03' (quarter-end month). None if unparseable."""
    m = re.match(r"([A-Za-z]{3})\s+(\d{4})", label.strip())
    if not m or m.group(1) not in _MONTH:
        return None
    return f"{m.group(2)}-{_MONTH[m.group(1)]}"


def _num(cell: str):
    """'47.25%' -> 47.25 ; '73,876' -> 73876 ; '' -> None."""
    s = re.sub(r"[,%\s]", "", re.sub(r"<[^>]+>", "", cell)).strip()
    if not s or s in ("-", "—"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _extract_quarterly_table(html: str) -> str | None:
    s = html.find('<div id="quarterly-shp"')
    if s < 0:
        return None
    e = html.find('<div id="yearly-shp"')
    return html[s:e] if e > s else html[s:s + 9000]


def fetch_shareholding(symbol: str, session: requests.Session | None = None) -> list[dict]:
    """Return per-quarter shareholding rows for one symbol (screener). Empty on
    miss. Tries consolidated then standalone; raises only on transport error."""
    sess = session or requests.Session()
    block = None
    for variant in ("consolidated/", ""):
        url = _BASE.format(sym=symbol.upper(), variant=variant)
        resp = sess.get(url, headers=_UA, timeout=20)
        if resp.status_code == 404:
            continue
        resp.raise_for_status()
        block = _extract_quarterly_table(resp.text)
        if block:
            break
    if not block:
        return []

    trs = re.findall(r"<tr[^>]*>(.*?)</tr>", block, re.S)
    quarters: list[str] = []
    fields: dict[str, list] = {}
    for tr in trs:
        cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip()
                 for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)]
        cells = [c for c in cells if c]
        if not cells:
            continue
        label = re.sub(r"&nbsp;?\+?", "", cells[0]).strip().lower()
        if not quarters and cells[0] and cells[0][:3] in _MONTH:
            quarters = [_quarter_tag(c) for c in cells]
        elif label in _ROW_MAP:
            fields[_ROW_MAP[label]] = cells[1:]

    now = int(datetime.now(timezone.utc).timestamp())
    rows = []
    for i, q in enumerate(quarters):
        if q is None:
            continue
        def val(f):
            vals = fields.get(f)
            return _num(vals[i]) if vals and i < len(vals) else None
        prom = val("promoter_pct")
        n_sh = val("n_public_shareholders")
        rows.append({
            "symbol": symbol.upper(), "quarter": q,
            "promoter_pct": prom, "promoter_pledge_pct": None,
            "fii_pct": val("fii_pct"), "dii_pct": val("dii_pct"),
            "public_pct": val("public_pct"),
            "n_public_shareholders": int(n_sh) if n_sh is not None else None,
            "free_float_pct": round(100 - prom, 2) if prom is not None else None,
            "source": SOURCE, "fetched_ts": now,
        })
    return rows


def ingest_universe(symbols, conn=None, *, pause: float = 0.8,
                    progress_every: int = 50) -> dict:
    """Fetch + upsert shareholding for a symbol list. Per-symbol failures are
    logged and counted, never crash the batch. Returns a summary."""
    sess = requests.Session()
    summary = {"fetched": 0, "no_data": 0, "failed": 0, "rows": 0, "n": len(symbols)}
    with db._maybe_conn(conn) as c:
        db.init_db(c)
        for i, sym in enumerate(symbols, 1):
            try:
                rows = fetch_shareholding(sym, session=sess)
                if not rows:
                    summary["no_data"] += 1
                else:
                    for r in rows:
                        db.upsert_shareholding(r, c)
                    summary["fetched"] += 1
                    summary["rows"] += len(rows)
            except Exception as exc:  # noqa: BLE001 — never sink the batch
                summary["failed"] += 1
                print(f"[structural] {sym} failed: {type(exc).__name__} {str(exc)[:70]}")
            if progress_every and i % progress_every == 0:
                c.commit()
                print(f"[structural] {i}/{len(symbols)}  fetched {summary['fetched']} "
                      f"no_data {summary['no_data']} failed {summary['failed']}", flush=True)
            time.sleep(pause)
    print(f"[structural] DONE fetched {summary['fetched']} / no_data {summary['no_data']} "
          f"/ failed {summary['failed']}  ({summary['rows']} quarter-rows)")
    return summary


if __name__ == "__main__":
    import sys
    for s in (sys.argv[1:] or ["PHOENIXLTD", "HFCL", "CUPID"]):
        rows = fetch_shareholding(s)
        latest = rows[-1] if rows else {}
        print(f"{s:<12} quarters={len(rows)}  latest={latest.get('quarter')}: "
              f"prom {latest.get('promoter_pct')} fii {latest.get('fii_pct')} "
              f"dii {latest.get('dii_pct')} pub {latest.get('public_pct')} "
              f"holders {latest.get('n_public_shareholders')}")
