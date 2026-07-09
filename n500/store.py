"""
n500/store.py — persistence for the N500 momentum scanner (own tables).

Shares scanner.db (via db.connect / db._maybe_conn) but keeps its own tables so
this scanner stays cleanly separate from the manipulation brain/state machine:
    n500_shortlist — EOD stage output (spike + value passers), per scan_date
    n500_hits      — live final hits (all three legs), per scan_ts (many/day)
"""

from __future__ import annotations

import sqlite3

from db import _maybe_conn

_SCHEMA = """
CREATE TABLE IF NOT EXISTS n500_shortlist (
    scan_date    TEXT NOT NULL,
    symbol       TEXT NOT NULL,
    spike_ratio  REAL,
    turnover     REAL,          -- Rs (already converted from bhavcopy lacs)
    close_yday   REAL,
    PRIMARY KEY (scan_date, symbol)
);

CREATE TABLE IF NOT EXISTS n500_hits (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_ts          TEXT NOT NULL,
    scan_date        TEXT,
    symbol           TEXT,
    spike_ratio      REAL,
    turnover         REAL,
    close_yday       REAL,
    ltp              REAL,
    pct_above_close  REAL
);
CREATE INDEX IF NOT EXISTS idx_n500_hits_ts ON n500_hits(scan_ts);
"""


def init_n500(conn: sqlite3.Connection | None = None) -> None:
    """Create the n500 tables if absent. Non-destructive, idempotent."""
    with _maybe_conn(conn) as c:
        c.executescript(_SCHEMA)


def save_shortlist(scan_date: str, hits, conn: sqlite3.Connection | None = None) -> int:
    """Replace the shortlist for a scan_date. ``hits`` are ScanHit objects."""
    with _maybe_conn(conn) as c:
        c.execute("DELETE FROM n500_shortlist WHERE scan_date = ?", (scan_date,))
        c.executemany(
            "INSERT INTO n500_shortlist (scan_date, symbol, spike_ratio, turnover, close_yday) "
            "VALUES (?, ?, ?, ?, ?)",
            [(scan_date, h.symbol, h.spike_ratio, h.turnover_yday, h.close_yday) for h in hits],
        )
    return len(hits)


def get_shortlist(scan_date: str, conn: sqlite3.Connection | None = None) -> list[dict]:
    with _maybe_conn(conn) as c:
        rows = c.execute(
            "SELECT * FROM n500_shortlist WHERE scan_date = ? ORDER BY spike_ratio DESC",
            (scan_date,),
        ).fetchall()
        return [dict(r) for r in rows]


def latest_shortlist_date(conn: sqlite3.Connection | None = None) -> str | None:
    with _maybe_conn(conn) as c:
        row = c.execute("SELECT MAX(scan_date) AS d FROM n500_shortlist").fetchone()
        return row["d"] if row and row["d"] else None


def save_hits(scan_ts: str, scan_date: str, hits,
              conn: sqlite3.Connection | None = None) -> int:
    """Append one live scan's final hits to n500_hits (many runs per day)."""
    with _maybe_conn(conn) as c:
        c.executemany(
            "INSERT INTO n500_hits (scan_ts, scan_date, symbol, spike_ratio, "
            "turnover, close_yday, ltp, pct_above_close) VALUES (?,?,?,?,?,?,?,?)",
            [(scan_ts, scan_date, h.symbol, h.spike_ratio, h.turnover_yday,
              h.close_yday, h.ltp,
              (h.ltp / h.close_yday - 1) * 100 if h.ltp and h.close_yday else None)
             for h in hits],
        )
    return len(hits)


def latest_hits(conn: sqlite3.Connection | None = None) -> dict:
    """Most recent live scan's hits (the batch sharing the newest scan_ts)."""
    with _maybe_conn(conn) as c:
        ts = c.execute("SELECT MAX(scan_ts) AS t FROM n500_hits").fetchone()
        ts = ts["t"] if ts else None
        if not ts:
            return {"scan_ts": None, "rows": []}
        rows = c.execute(
            "SELECT * FROM n500_hits WHERE scan_ts = ? ORDER BY spike_ratio DESC", (ts,)
        ).fetchall()
        return {"scan_ts": ts, "rows": [dict(r) for r in rows]}
