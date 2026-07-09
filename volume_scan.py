"""
volume_scan.py — Nifty 500 volume-surge scan (dashboard-backed, reusable).

Filters (user-defined):
  1. today's volume > average of the prior 5 trading days
  2. today's volume - previous day's volume > 1,000,000 shares
  3. today's open > previous day's close (gap-up open)

"Today" resolution:
  - LIVE mode: market hours + valid Kite token -> today's volume from kite.quote
    (baseline = last 5 completed bhavcopy days).
  - EOD mode (default/off-hours): "today" = the latest published bhavcopy day,
    baseline = the 5 days before it. Same filters, fully token-free.

Results are written to volscan_results.json (gitignored) with run metadata;
the dashboard's "Vol surge (N500)" tab reads and can re-run it.

A volume surge alone is NOT accumulation — it can be news, results, blocks,
index flows or churn. Delivery % (next bhavcopy) is the separator.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import universe
from bhavcopy import _new_session, fetch_bhavcopy, latest_trading_day

RESULTS_PATH = Path(__file__).parent / "volscan_results.json"
JUMP_MIN = 1_000_000          # filter 2: today - prev_day must exceed this
BASELINE_DAYS = 5
IST = ZoneInfo("Asia/Kolkata")


def _market_open_now() -> bool:
    now = datetime.now(IST)
    return (now.weekday() < 5
            and now.replace(hour=9, minute=15) <= now <= now.replace(hour=15, minute=30))


def _fetch_recent_bhavcopy_volumes(n_days: int) -> dict:
    """date -> {SYMBOL: {vol, open, prev_close}} for the last n_days sessions."""
    sess = _new_session()
    out: dict = {}
    d = latest_trading_day()
    guard = 0
    while len(out) < n_days and guard < n_days * 3:
        guard += 1
        if d.weekday() < 5:
            try:
                bc = fetch_bhavcopy(d, session=sess)
                out[d] = {
                    sym.upper(): {"vol": v, "open": o, "prev_close": pc}
                    for sym, v, o, pc in zip(bc["symbol"], bc["traded_qty"],
                                             bc["open"], bc["prev_close"])
                }
            except requests.HTTPError:
                pass  # holiday
        d -= timedelta(days=1)
    return out


def _live_volumes(symbols: list[str]) -> dict | None:
    """SYMBOL -> today's live volume via kite.quote, or None if no valid token."""
    import auth
    if not auth._load_cached_token():
        return None
    try:
        kite = auth.get_kite()
        vols: dict = {}
        for i in range(0, len(symbols), 250):
            q = kite.quote([f"NSE:{s}" for s in symbols[i:i + 250]])
            for key, v in q.items():
                ohlc = v.get("ohlc") or {}
                vols[key.split(":", 1)[1].upper()] = {
                    "vol": v.get("volume") or 0, "ltp": v.get("last_price"),
                    # in a live session, quote ohlc.close = PREVIOUS day's close
                    "open": ohlc.get("open"), "prev_close": ohlc.get("close"),
                }
            time.sleep(0.35)
        return vols
    except Exception as exc:  # noqa: BLE001 — fall back to EOD mode
        print(f"[volscan] live quotes failed ({exc}); falling back to EOD mode")
        return None


def run_scan(jump_min: int = JUMP_MIN) -> dict:
    """Run the scan; persist and return {meta, rows}."""
    n500 = sorted(set(universe.index_constituents("ind_nifty500list.csv")))
    live = _live_volumes(n500) if _market_open_now() else None
    # EOD mode needs baseline+today+prev from bhavcopy => 1 extra day
    days = _fetch_recent_bhavcopy_volumes(BASELINE_DAYS + 1)
    dates = sorted(days.keys(), reverse=True)  # newest first

    if live is not None:
        mode = "live"
        today_label = datetime.now(IST).strftime("%Y-%m-%d (live)")
        baseline_dates, prev_date = dates[:BASELINE_DAYS], dates[0]
    else:
        mode = "eod"
        today_label = str(dates[0])
        baseline_dates, prev_date = dates[1:BASELINE_DAYS + 1], dates[1]

    rows = []
    for s in n500:
        su = s.upper()
        if live is not None:
            t = live.get(su) or {}
        else:
            t = days[dates[0]].get(su) or {}
        today_vol, open_, prev_close = t.get("vol"), t.get("open"), t.get("prev_close")
        prev_rec = days[prev_date].get(su) or {}
        prev = prev_rec.get("vol")
        base = [days[d][su]["vol"] for d in baseline_dates if su in days[d]]
        if today_vol is None or prev is None or len(base) < 3:
            continue
        avg5 = sum(base) / len(base)
        gap_up = (open_ is not None and prev_close is not None
                  and prev_close > 0 and open_ > prev_close)
        if today_vol > avg5 and (today_vol - prev) > jump_min and gap_up:
            rows.append({
                "symbol": s, "today_vol": int(today_vol), "avg5": int(avg5),
                "prev_vol": int(prev), "jump": int(today_vol - prev),
                "x_avg": round(today_vol / avg5, 1) if avg5 else None,
                "open": open_, "prev_close": prev_close,
                "gap_pct": round((open_ / prev_close - 1) * 100, 2),
                "ltp": t.get("ltp"),
            })
    rows.sort(key=lambda r: r["jump"], reverse=True)

    result = {
        "meta": {
            "ran_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
            "mode": mode, "today": today_label,
            "baseline": [str(d) for d in baseline_dates], "prev_day": str(prev_date),
            "universe": "Nifty 500", "n_universe": len(n500),
            "filters": (f"today > 5d avg AND today - prev > {jump_min:,} "
                        f"AND open > prev close (gap-up)"),
            "n_pass": len(rows),
        },
        "rows": rows,
    }
    RESULTS_PATH.write_text(json.dumps(result))
    return result


def load_results() -> dict:
    """Last saved scan results, or an empty shell if never run."""
    if RESULTS_PATH.exists():
        try:
            return json.loads(RESULTS_PATH.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {"meta": None, "rows": []}


if __name__ == "__main__":
    res = run_scan()
    m = res["meta"]
    print(f"[volscan] {m['mode']} mode | today={m['today']} | pass={m['n_pass']}")
    for r in res["rows"][:15]:
        print(f"  {r['symbol']:<13} today {r['today_vol']:>12,} avg5 {r['avg5']:>11,} "
              f"jump {r['jump']:>12,} x{r['x_avg']:<6} gap {r['gap_pct']:+.1f}%")
