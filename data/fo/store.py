"""
data/fo/store.py — persistence for the F&O positioning tracker (own fo_* tables).

Sibling tool: shares scanner.db (via db.connect / db._maybe_conn) but writes ONLY
fo_* tables — never the manipulation brain/state machine (CLAUDE.md / FO_OI_MVP).

    fo_contracts        — one row per futures contract per day (STF/IDF)
    fo_options          — one row per option contract per day (STO/IDO), for
                          Phase-3 PCR; stored now, not processed yet
    fo_underlying_daily — fo_aggregate.UnderlyingDay per underlying per day
                          (the rollover-robust aggregate; regimes read from here)
"""

from __future__ import annotations

import sqlite3
from typing import Iterable, Mapping

from db import _maybe_conn

_SCHEMA = """
CREATE TABLE IF NOT EXISTS fo_contracts (
    trade_date       TEXT NOT NULL,          -- ISO 'YYYY-MM-DD'
    underlying       TEXT NOT NULL,
    expiry           TEXT NOT NULL,          -- ISO 'YYYY-MM-DD'
    instrument_type  TEXT NOT NULL,          -- STF (stock fut) | IDF (index fut)
    oi               REAL,                   -- open interest (units of underlying)
    volume           REAL,
    close            REAL,
    PRIMARY KEY (trade_date, underlying, expiry, instrument_type)
);
CREATE INDEX IF NOT EXISTS idx_fo_contracts_ul ON fo_contracts(underlying, trade_date);

CREATE TABLE IF NOT EXISTS fo_options (
    trade_date   TEXT NOT NULL,
    underlying   TEXT NOT NULL,
    expiry       TEXT NOT NULL,
    strike       REAL NOT NULL,
    option_type  TEXT NOT NULL,              -- CE | PE
    oi           REAL,
    volume       REAL,
    PRIMARY KEY (trade_date, underlying, expiry, strike, option_type)
);
CREATE INDEX IF NOT EXISTS idx_fo_options_ul ON fo_options(underlying, trade_date);

CREATE TABLE IF NOT EXISTS fo_underlying_daily (
    underlying    TEXT NOT NULL,
    trade_date    TEXT NOT NULL,
    total_oi      REAL,
    near_oi       REAL,
    next_oi       REAL,
    far_oi        REAL,
    near_expiry   TEXT,
    n_contracts   INTEGER,
    close_near    REAL,
    volume_total  REAL,
    PRIMARY KEY (underlying, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_fo_ul_daily_date ON fo_underlying_daily(trade_date);

CREATE TABLE IF NOT EXISTS fo_scan_results (
    trade_date          TEXT NOT NULL,
    underlying          TEXT NOT NULL,
    scan_ts             TEXT,
    regime              TEXT,
    streak              INTEGER,
    persistent          INTEGER,
    oi_pctile           REAL,
    delivery_jump_z     REAL,
    delivery_confirmed  TEXT,
    pcr                 REAL,
    rank_score          REAL,
    rank                INTEGER,
    PRIMARY KEY (trade_date, underlying)
);
CREATE INDEX IF NOT EXISTS idx_fo_scan_rank ON fo_scan_results(trade_date, rank);

CREATE TABLE IF NOT EXISTS fo_participant (
    trade_date          TEXT NOT NULL,
    client_type         TEXT NOT NULL,          -- Client | DII | FII | Pro | TOTAL
    fut_idx_long        REAL, fut_idx_short  REAL,
    fut_stk_long        REAL, fut_stk_short  REAL,
    opt_idx_call_long   REAL, opt_idx_put_long   REAL,
    opt_idx_call_short  REAL, opt_idx_put_short  REAL,
    opt_stk_call_long   REAL, opt_stk_put_long   REAL,
    opt_stk_call_short  REAL, opt_stk_put_short  REAL,
    total_long          REAL, total_short   REAL,
    PRIMARY KEY (trade_date, client_type)
);
"""

# fo_participant column order (matches the NSE CSV, ex the client_type key)
PARTICIPANT_COLS = (
    "fut_idx_long", "fut_idx_short", "fut_stk_long", "fut_stk_short",
    "opt_idx_call_long", "opt_idx_put_long", "opt_idx_call_short", "opt_idx_put_short",
    "opt_stk_call_long", "opt_stk_put_long", "opt_stk_call_short", "opt_stk_put_short",
    "total_long", "total_short",
)


def init_fo(conn: sqlite3.Connection | None = None) -> None:
    """Create the fo_* tables if absent. Non-destructive, idempotent."""
    with _maybe_conn(conn) as c:
        c.executescript(_SCHEMA)


def save_contracts(records: Iterable[tuple], conn: sqlite3.Connection | None = None) -> int:
    """Upsert futures rows: (trade_date, underlying, expiry, instrument_type, oi, volume, close)."""
    records = list(records)
    if not records:
        return 0
    sql = (
        "INSERT INTO fo_contracts "
        "(trade_date, underlying, expiry, instrument_type, oi, volume, close) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(trade_date, underlying, expiry, instrument_type) DO UPDATE SET "
        "oi=excluded.oi, volume=excluded.volume, close=excluded.close"
    )
    with _maybe_conn(conn) as c:
        c.executemany(sql, records)
    return len(records)


def save_options(records: Iterable[tuple], conn: sqlite3.Connection | None = None) -> int:
    """Upsert option rows: (trade_date, underlying, expiry, strike, option_type, oi, volume)."""
    records = list(records)
    if not records:
        return 0
    sql = (
        "INSERT INTO fo_options "
        "(trade_date, underlying, expiry, strike, option_type, oi, volume) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(trade_date, underlying, expiry, strike, option_type) DO UPDATE SET "
        "oi=excluded.oi, volume=excluded.volume"
    )
    with _maybe_conn(conn) as c:
        c.executemany(sql, records)
    return len(records)


def save_underlying_days(days: Iterable[Mapping], conn: sqlite3.Connection | None = None) -> int:
    """Upsert UnderlyingDay.to_dict() rows into fo_underlying_daily."""
    days = list(days)
    if not days:
        return 0
    cols = ("underlying", "trade_date", "total_oi", "near_oi", "next_oi", "far_oi",
            "near_expiry", "n_contracts", "close_near", "volume_total")
    sql = (
        f"INSERT INTO fo_underlying_daily ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)}) "
        "ON CONFLICT(underlying, trade_date) DO UPDATE SET "
        + ", ".join(f"{c}=excluded.{c}" for c in cols if c not in ("underlying", "trade_date"))
    )
    rows = [tuple(d[c] for c in cols) for d in days]
    with _maybe_conn(conn) as c:
        c.executemany(sql, rows)
    return len(rows)


def has_day(trade_date: str, conn: sqlite3.Connection | None = None) -> bool:
    """True if fo_underlying_daily already has this date — lets backfill resume."""
    with _maybe_conn(conn) as c:
        r = c.execute(
            "SELECT 1 FROM fo_underlying_daily WHERE trade_date = ? LIMIT 1", (trade_date,)
        ).fetchone()
        return r is not None


def ingested_dates(conn: sqlite3.Connection | None = None) -> list[str]:
    with _maybe_conn(conn) as c:
        rows = c.execute(
            "SELECT DISTINCT trade_date FROM fo_underlying_daily ORDER BY trade_date"
        ).fetchall()
        return [r[0] for r in rows]


def get_underlying_series(underlying: str, conn: sqlite3.Connection | None = None) -> list[dict]:
    """Full daily aggregate series for one underlying, oldest first (Phase-2 input)."""
    with _maybe_conn(conn) as c:
        rows = c.execute(
            "SELECT * FROM fo_underlying_daily WHERE underlying = ? ORDER BY trade_date",
            (underlying,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_options(underlying: str, trade_date: str, *, expiry: str | None = None,
                conn: sqlite3.Connection | None = None) -> list[dict]:
    """Option rows for an underlying on a date (optionally one expiry) — PCR/strikes."""
    q = "SELECT * FROM fo_options WHERE underlying = ? AND trade_date = ?"
    params: list = [underlying, trade_date]
    if expiry:
        q += " AND expiry = ?"
        params.append(expiry)
    with _maybe_conn(conn) as c:
        return [dict(r) for r in c.execute(q, params).fetchall()]


def option_expiries(underlying: str, trade_date: str,
                    conn: sqlite3.Connection | None = None) -> list[str]:
    """Distinct option expiries for an underlying on a date, ascending (near first)."""
    with _maybe_conn(conn) as c:
        return [r[0] for r in c.execute(
            "SELECT DISTINCT expiry FROM fo_options WHERE underlying = ? AND trade_date = ? "
            "ORDER BY expiry", (underlying, trade_date)).fetchall()]


_SCAN_COLS = ("trade_date", "underlying", "scan_ts", "regime", "streak", "persistent",
              "oi_pctile", "delivery_jump_z", "delivery_confirmed", "pcr",
              "rank_score", "rank")


def save_scan_results(scan_ts: str, trade_date: str, rows, conn: sqlite3.Connection | None = None) -> int:
    """Upsert one scan's ranked rows into fo_scan_results (one row per underlying/day)."""
    rows = list(rows)
    if not rows:
        return 0
    sql = (
        f"INSERT INTO fo_scan_results ({', '.join(_SCAN_COLS)}) "
        f"VALUES ({', '.join('?' for _ in _SCAN_COLS)}) "
        "ON CONFLICT(trade_date, underlying) DO UPDATE SET "
        + ", ".join(f"{c}=excluded.{c}" for c in _SCAN_COLS if c not in ("trade_date", "underlying"))
    )
    recs = [(trade_date, r["underlying"], scan_ts, r["regime"], r["streak"],
             1 if r.get("persistent") else 0, r.get("oi_pctile"), r.get("delivery_jump_z"),
             r.get("delivery_confirmed"), r.get("pcr"), r.get("rank_score"), r.get("rank"))
            for r in rows]
    with _maybe_conn(conn) as c:
        c.executemany(sql, recs)
    return len(recs)


def get_scan_results(trade_date: str | None = None, conn: sqlite3.Connection | None = None) -> list[dict]:
    """Ranked scan rows for a date (latest date if None), best rank first."""
    with _maybe_conn(conn) as c:
        if trade_date is None:
            row = c.execute("SELECT MAX(trade_date) d FROM fo_scan_results").fetchone()
            trade_date = row["d"] if row else None
        if not trade_date:
            return []
        return [dict(r) for r in c.execute(
            "SELECT * FROM fo_scan_results WHERE trade_date = ? ORDER BY rank",
            (trade_date,)).fetchall()]


def save_participant(records, conn: sqlite3.Connection | None = None) -> int:
    """Upsert participant-OI rows. Each record: (trade_date, client_type, *14 cols)."""
    records = list(records)
    if not records:
        return 0
    cols = ("trade_date", "client_type") + PARTICIPANT_COLS
    sql = (
        f"INSERT INTO fo_participant ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)}) "
        "ON CONFLICT(trade_date, client_type) DO UPDATE SET "
        + ", ".join(f"{c}=excluded.{c}" for c in PARTICIPANT_COLS)
    )
    with _maybe_conn(conn) as c:
        c.executemany(sql, records)
    return len(records)


def get_participant(trade_date: str, conn: sqlite3.Connection | None = None) -> list[dict]:
    with _maybe_conn(conn) as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM fo_participant WHERE trade_date = ?", (trade_date,)).fetchall()]


def participant_dates(conn: sqlite3.Connection | None = None) -> list[str]:
    with _maybe_conn(conn) as c:
        return [r[0] for r in c.execute(
            "SELECT DISTINCT trade_date FROM fo_participant ORDER BY trade_date").fetchall()]


def has_participant_day(trade_date: str, conn: sqlite3.Connection | None = None) -> bool:
    with _maybe_conn(conn) as c:
        return c.execute("SELECT 1 FROM fo_participant WHERE trade_date = ? LIMIT 1",
                         (trade_date,)).fetchone() is not None


def coverage(conn: sqlite3.Connection | None = None) -> dict:
    """Quick summary of what's ingested — for spot-checks and the console."""
    with _maybe_conn(conn) as c:
        row = c.execute(
            "SELECT COUNT(*) n, MIN(trade_date) mn, MAX(trade_date) mx, "
            "COUNT(DISTINCT trade_date) days, COUNT(DISTINCT underlying) uls "
            "FROM fo_underlying_daily"
        ).fetchone()
        return dict(row) if row else {}
