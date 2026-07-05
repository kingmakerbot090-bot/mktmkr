"""
bhavcopy.py — NSE end-of-day OHLCV + delivery % from the security bhavcopy.

Delivery % is NOT available from Kite. It comes from NSE's
"sec_bhavdata_full" CSV, published daily after market close. This file gives,
per symbol (EQ series):
    open, high, low, close, last, prev_close, traded_qty, turnover,
    no_of_trades, deliverable_qty, delivery_pct

Rising delivery % (people taking delivery rather than intraday churn) is a key
accumulation signal, so this module is the source of truth for it.

Public API:
    fetch_bhavcopy(date) -> pd.DataFrame   # one trading day, EQ series only
    latest_trading_day() -> date           # most recent weekday (holiday-naive)

Notes:
  - NSE serves this behind a referer/cookie check; we mimic a browser session.
  - Weekends return nothing; NSE holidays will 404 — callers should handle the
    empty/None result and step back a day. Holiday calendar is out of MVP scope.
"""

from __future__ import annotations

import io
from datetime import date, datetime, timedelta

import pandas as pd
import requests

# sec_bhavdata_full URL pattern (DDMMYYYY)
_URL = "https://archives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv"

# NSE blocks plain programmatic GETs; a browser-like session with a prior
# homepage hit to pick up cookies is the reliable pattern.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/csv,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

# raw NSE column names -> our tidy names
_COLMAP = {
    "SYMBOL": "symbol",
    "SERIES": "series",
    "DATE1": "date",
    "PREV_CLOSE": "prev_close",
    "OPEN_PRICE": "open",
    "HIGH_PRICE": "high",
    "LOW_PRICE": "low",
    "LAST_PRICE": "last",
    "CLOSE_PRICE": "close",
    "AVG_PRICE": "avg_price",
    "TTL_TRD_QNTY": "traded_qty",
    "TURNOVER_LACS": "turnover_lacs",
    "NO_OF_TRADES": "no_of_trades",
    "DELIV_QTY": "deliverable_qty",
    "DELIV_PER": "delivery_pct",
}

_NUMERIC = [
    "prev_close", "open", "high", "low", "last", "close", "avg_price",
    "traded_qty", "turnover_lacs", "no_of_trades", "deliverable_qty",
    "delivery_pct",
]


def _new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(_HEADERS)
    # prime cookies; ignore failure, the archive host is often lenient
    try:
        s.get("https://www.nseindia.com/", timeout=10)
    except requests.RequestException:
        pass
    return s


def fetch_bhavcopy(d: date, session: requests.Session | None = None) -> pd.DataFrame:
    """Fetch the security bhavcopy for a date; return a tidy EQ-only DataFrame.

    Raises requests.HTTPError on a non-200 (e.g. holiday/weekend 404), so the
    caller can catch and step to the previous trading day.
    """
    ddmmyyyy = d.strftime("%d%m%Y")
    url = _URL.format(ddmmyyyy=ddmmyyyy)
    sess = session or _new_session()
    resp = sess.get(url, timeout=20)
    resp.raise_for_status()

    df = pd.read_csv(io.StringIO(resp.text))
    df.columns = [c.strip() for c in df.columns]
    df = df.rename(columns={k: v for k, v in _COLMAP.items() if k in df.columns})

    # EQ series only — the manipulation universe is cash-segment equities
    df = df[df["series"].str.strip() == "EQ"].copy()

    for col in _NUMERIC:
        if col in df.columns:
            # NSE pads with spaces and uses '-' for missing deliverables
            df[col] = pd.to_numeric(
                df[col].astype(str).str.strip().replace({"-": None}),
                errors="coerce",
            )

    df["symbol"] = df["symbol"].str.strip()
    df["date"] = pd.to_datetime(df["date"].str.strip(), format="%d-%b-%Y").dt.date
    keep = ["symbol", "date", "open", "high", "low", "close", "prev_close",
            "traded_qty", "turnover_lacs", "no_of_trades",
            "deliverable_qty", "delivery_pct"]
    return df[[c for c in keep if c in df.columns]].reset_index(drop=True)


def latest_trading_day(today: date | None = None) -> date:
    """Most recent weekday (holiday-naive). Caller still handles holiday 404s."""
    d = today or datetime.now().date()
    while d.weekday() >= 5:  # 5=Sat, 6=Sun
        d -= timedelta(days=1)
    return d


def fetch_latest(max_lookback: int = 5) -> pd.DataFrame:
    """Fetch the most recent available bhavcopy, stepping back over holidays."""
    sess = _new_session()
    d = latest_trading_day()
    last_err: Exception | None = None
    for _ in range(max_lookback):
        try:
            return fetch_bhavcopy(d, session=sess)
        except requests.HTTPError as e:
            last_err = e
            d -= timedelta(days=1)
            while d.weekday() >= 5:
                d -= timedelta(days=1)
    raise RuntimeError(f"No bhavcopy in last {max_lookback} days") from last_err


if __name__ == "__main__":
    out = fetch_latest()
    print(f"Rows: {len(out)}  Date: {out['date'].iloc[0] if len(out) else 'n/a'}")
    print(out.sort_values("delivery_pct", ascending=False).head(10).to_string())
