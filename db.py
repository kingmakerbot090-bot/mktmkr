"""
db.py — SQLite storage for the accumulation scanner.

Per CLAUDE.md we log to SQLite (not print) anything we'd want to backtest:
EOD candles + delivery %, computed EOD scores / daily watchlist, live depth
ticks, and fired alerts. One file, four tables, plain helpers.

Tables:
    candles            — EOD OHLCV (+ delivery % from bhavcopy where available)
    scores             — per-symbol EOD signal values + composite + watchlist rank
    ticks              — live order-book snapshots and the signals derived per tick
    alerts             — threshold crossings worth a human look
    stock_state        — "brain" lifecycle state per stock (BRAIN_MVP)
    state_transitions  — append-only audit trail of every state change

Public API:
    connect(path=DB_PATH) -> sqlite3.Connection
    init_db(conn=None)                       # idempotent schema creation
    insert_candles(df, conn=None)            # tidy bhavcopy/historical frame
    upsert_score(row, conn=None)
    insert_tick(row, conn=None)
    insert_alert(row, conn=None)
    get_candles(symbol, conn=None) -> pd.DataFrame
    get_watchlist(date, conn=None) -> pd.DataFrame
    latest_candle_date(conn=None) -> str | None

All write helpers accept an optional connection so callers can batch inside a
single transaction; if omitted, a short-lived connection to DB_PATH is used.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any, Iterator, Mapping

import pandas as pd

DB_PATH = Path(__file__).parent / "scanner.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
    symbol           TEXT    NOT NULL,
    date             TEXT    NOT NULL,           -- ISO 'YYYY-MM-DD'
    open             REAL,
    high             REAL,
    low              REAL,
    close            REAL,
    prev_close       REAL,
    volume           INTEGER,
    deliverable_qty  INTEGER,
    delivery_pct     REAL,
    PRIMARY KEY (symbol, date)
);
CREATE INDEX IF NOT EXISTS idx_candles_date ON candles(date);

CREATE TABLE IF NOT EXISTS scores (
    symbol         TEXT    NOT NULL,
    date           TEXT    NOT NULL,
    volume_z       REAL,
    delivery_jump  REAL,
    pv_divergence  REAL,
    composite      REAL,
    rank           INTEGER,
    PRIMARY KEY (symbol, date)
);
CREATE INDEX IF NOT EXISTS idx_scores_date_rank ON scores(date, rank);

CREATE TABLE IF NOT EXISTS ticks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                TEXT    NOT NULL,          -- ISO timestamp of the tick
    instrument_token  INTEGER NOT NULL,
    symbol            TEXT,
    last_price        REAL,
    volume            INTEGER,
    total_bid_qty     INTEGER,
    total_ask_qty     INTEGER,
    bid_orders        INTEGER,                   -- summed order count, bid side
    ask_orders        INTEGER,                   -- summed order count, ask side
    obi               REAL,                      -- order-book imbalance
    bidder_div        REAL,                      -- bid vs ask order-count divergence
    -- temporal (rolling-window) depth features, when a tracker is in use
    bidder_div_persistence REAL,                 -- share of window one-sided
    bid_qty_flicker        REAL,                 -- bid depth churn ratio
    bid_orders_flicker     REAL,                 -- bid order-count churn ratio
    max_bid_withdrawal     REAL,                 -- worst 1-tick bid depth drop
    temporal_flags         TEXT                  -- e.g. 'stack_then_pull,order_flicker'
);
CREATE INDEX IF NOT EXISTS idx_ticks_token_ts ON ticks(instrument_token, ts);

CREATE TABLE IF NOT EXISTS alerts (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                TEXT    NOT NULL,
    symbol            TEXT,
    instrument_token  INTEGER,
    composite         REAL,
    message           TEXT,
    alert_type        TEXT,                  -- 'live' (composite/temporal) | 'bid_stack'
    severity          REAL,                  -- bid-stack severity
    qty_ratio         REAL,                  -- bid_qty / ask_qty
    bidder_ratio      REAL,                  -- bid_orders / ask_orders
    is_thin           INTEGER,               -- 0/1 thin-name gate
    demand_not_transacting INTEGER,          -- 0/1 stacked but barely executing
    stack_tag         TEXT                   -- 'persisted' | 'pulled' (Phase 3 pairing)
);
CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts(ts);

-- "Brain" state machine (BRAIN_MVP). One row per stock in the lifecycle.
-- EOD and live evidence are kept SEPARATE and visible — never collapsed into
-- one opaque number (CLAUDE.md / framing rule).
CREATE TABLE IF NOT EXISTS stock_state (
    symbol                TEXT    PRIMARY KEY,
    state                 TEXT    NOT NULL,        -- CANDIDATE|WATCHING|FLAGGED|COOLING|EXPIRED
    confidence            REAL    DEFAULT 0,       -- seeded by EOD, updated by live
    eod_score             REAL,                    -- last EOD composite (the gate)
    eod_signature_json    TEXT,                    -- last EOD evidence, human-visible
    live_last_confirm_ts  INTEGER,                 -- epoch s of last live confirmation
    live_evidence_json    TEXT,                    -- last live evidence, human-visible
    entered_state_ts      INTEGER,                 -- epoch s this state was entered
    last_update_ts        INTEGER,                 -- epoch s of last touch
    days_in_state         INTEGER DEFAULT 0,       -- persistence in current state
    decay_clock           INTEGER DEFAULT 0,       -- days below floor (-> EXPIRED)
    structural_json       TEXT                     -- operability evidence, SEPARATE
);
CREATE INDEX IF NOT EXISTS idx_stock_state_state ON stock_state(state);

-- Append-only audit trail: every state change, with the reason + evidence-level.
CREATE TABLE IF NOT EXISTS state_transitions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol      TEXT    NOT NULL,
    from_state  TEXT,                              -- NULL on first entry (UNIVERSE)
    to_state    TEXT    NOT NULL,
    reason      TEXT,                              -- human-readable why
    confidence  REAL,                              -- confidence at transition time
    ts          INTEGER NOT NULL                   -- epoch s
);
CREATE INDEX IF NOT EXISTS idx_transitions_symbol ON state_transitions(symbol, ts);

-- Structural / ownership layer (STRUCTURAL_MVP). Quarterly shareholding from
-- filings (screener.in / NSE). STALE BY DESIGN between quarters — every row is
-- quarter-tagged; never present as current-day fact. Feeds the operability gate.
CREATE TABLE IF NOT EXISTS shareholding (
    symbol                 TEXT    NOT NULL,
    quarter                TEXT    NOT NULL,     -- 'YYYY-MM' quarter-end (Mar->03)
    promoter_pct           REAL,
    promoter_pledge_pct    REAL,
    fii_pct                REAL,
    dii_pct                REAL,
    public_pct             REAL,
    n_public_shareholders  INTEGER,
    free_float_pct         REAL,                 -- 100 - promoter_pct
    source                 TEXT,                 -- 'screener' | 'nse'
    fetched_ts             INTEGER,
    PRIMARY KEY (symbol, quarter)
);
CREATE INDEX IF NOT EXISTS idx_shareholding_symbol ON shareholding(symbol, quarter);

-- Corporate events (announcements + corporate actions), keyword-classified.
-- One ingestion, two consumers: the catalyst gate (later) reads this too.
CREATE TABLE IF NOT EXISTS corp_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol      TEXT    NOT NULL,
    event_date  TEXT,                            -- ISO 'YYYY-MM-DD'
    category    TEXT,   -- PREF_ALLOTMENT|WARRANTS|RESULTS|ORDER_WIN|NAME_CHANGE|BONUS_SPLIT|OTHER
    headline    TEXT,
    url         TEXT,
    source      TEXT,
    fetched_ts  INTEGER,
    UNIQUE(symbol, event_date, category, headline)
);
CREATE INDEX IF NOT EXISTS idx_corp_events_symbol ON corp_events(symbol, event_date);

CREATE TABLE IF NOT EXISTS bulk_block_deals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol      TEXT    NOT NULL,
    deal_date   TEXT,                            -- ISO 'YYYY-MM-DD'
    deal_type   TEXT,                            -- BULK_BUY|BULK_SELL|BLOCK_BUY|BLOCK_SELL
    client_name TEXT,
    qty         INTEGER,
    price       REAL,
    source      TEXT,
    fetched_ts  INTEGER,
    UNIQUE(symbol, deal_date, deal_type, client_name, qty, price)
);
CREATE INDEX IF NOT EXISTS idx_deals_symbol ON bulk_block_deals(symbol, deal_date);
"""

# Columns the candles table accepts from an incoming DataFrame.
_CANDLE_FIELDS = [
    "symbol", "date", "open", "high", "low", "close", "prev_close",
    "volume", "deliverable_qty", "delivery_pct",
]


def connect(path: str | Path = DB_PATH) -> sqlite3.Connection:
    """Open a connection with sane defaults (row access by name, FK on).

    WAL + a busy timeout let the live ticker write while the dashboard reads the
    same file concurrently without 'database is locked' errors.
    """
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    try:
        conn.execute("PRAGMA journal_mode = WAL;")  # no-op for :memory:
    except sqlite3.OperationalError:
        pass
    return conn


@contextmanager
def _maybe_conn(conn: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
    """Yield ``conn`` if given (caller commits); else a temp conn we own."""
    if conn is not None:
        yield conn
        return
    owned = connect()
    try:
        yield owned
        owned.commit()
    finally:
        owned.close()


# Columns added after the original schema shipped — applied by _migrate to any
# pre-existing DB (non-destructive ALTER ... ADD COLUMN).
_TICK_TEMPORAL_COLS = [
    ("bidder_div_persistence", "REAL"),
    ("bid_qty_flicker", "REAL"),
    ("bid_orders_flicker", "REAL"),
    ("max_bid_withdrawal", "REAL"),
    ("temporal_flags", "TEXT"),
]
_ALERT_EXTRA_COLS = [
    ("alert_type", "TEXT"),
    ("severity", "REAL"),
    ("qty_ratio", "REAL"),
    ("bidder_ratio", "REAL"),
    ("is_thin", "INTEGER"),
    ("demand_not_transacting", "INTEGER"),
    ("stack_tag", "TEXT"),
]


def _add_missing_columns(c, table, cols) -> None:
    existing = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
    for col, decl in cols:
        if col not in existing:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def _migrate(c: sqlite3.Connection) -> None:
    """Add columns introduced after a DB was first created (non-destructive).

    Runs after the CREATE TABLE script, so indexes on the newly-added columns
    are created here (not in _SCHEMA) — on a pre-existing DB the column doesn't
    exist until this point.
    """
    _add_missing_columns(c, "ticks", _TICK_TEMPORAL_COLS)
    _add_missing_columns(c, "alerts", _ALERT_EXTRA_COLS)
    _add_missing_columns(c, "stock_state", [("structural_json", "TEXT")])
    c.execute("CREATE INDEX IF NOT EXISTS idx_alerts_type_symbol "
              "ON alerts(alert_type, symbol)")


def init_db(conn: sqlite3.Connection | None = None) -> None:
    """Create all tables/indexes if absent, then migrate. Safe to call repeatedly."""
    with _maybe_conn(conn) as c:
        c.executescript(_SCHEMA)
        _migrate(c)


def _as_iso(value: Any) -> Any:
    """Render date/Timestamp values as ISO 'YYYY-MM-DD' strings for storage."""
    if isinstance(value, (date, pd.Timestamp)):
        return pd.Timestamp(value).strftime("%Y-%m-%d")
    return value


def insert_candles(df: pd.DataFrame, conn: sqlite3.Connection | None = None) -> int:
    """Upsert a tidy bhavcopy/historical DataFrame into ``candles``.

    Recognized columns are taken from the frame; anything missing is stored as
    NULL (e.g. Kite candles have no delivery_pct). Re-inserting the same
    (symbol, date) overwrites — reruns are idempotent. Returns rows written.

    The historical frame uses a 'date' datetime and no 'symbol'; pass it with a
    'symbol' column added by the caller (one token = one symbol).
    """
    if df is None or df.empty:
        return 0
    cols = [c for c in _CANDLE_FIELDS if c in df.columns]
    if "symbol" not in cols or "date" not in cols:
        raise ValueError("candles frame must include 'symbol' and 'date'")

    placeholders = ", ".join("?" for _ in cols)
    sql = (
        f"INSERT INTO candles ({', '.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT(symbol, date) DO UPDATE SET "
        + ", ".join(f"{c}=excluded.{c}" for c in cols if c not in ("symbol", "date"))
    )

    rows: list[tuple] = []
    for rec in df[cols].itertuples(index=False, name=None):
        rows.append(tuple(_as_iso(v) for v in rec))

    with _maybe_conn(conn) as c:
        c.executemany(sql, rows)
    return len(rows)


def upsert_score(row: Mapping[str, Any], conn: sqlite3.Connection | None = None) -> None:
    """Insert/replace one EOD score row. Keys map to ``scores`` columns."""
    fields = ["symbol", "date", "volume_z", "delivery_jump",
              "pv_divergence", "composite", "rank"]
    vals = [_as_iso(row.get(f)) for f in fields]
    placeholders = ", ".join("?" for _ in fields)
    sql = (
        f"INSERT INTO scores ({', '.join(fields)}) VALUES ({placeholders}) "
        f"ON CONFLICT(symbol, date) DO UPDATE SET "
        + ", ".join(f"{f}=excluded.{f}" for f in fields if f not in ("symbol", "date"))
    )
    with _maybe_conn(conn) as c:
        c.execute(sql, vals)


def insert_tick(row: Mapping[str, Any], conn: sqlite3.Connection | None = None) -> None:
    """Append one live order-book tick + derived signals to ``ticks``."""
    fields = ["ts", "instrument_token", "symbol", "last_price", "volume",
              "total_bid_qty", "total_ask_qty", "bid_orders", "ask_orders",
              "obi", "bidder_div",
              "bidder_div_persistence", "bid_qty_flicker", "bid_orders_flicker",
              "max_bid_withdrawal", "temporal_flags"]
    vals = [_as_iso(row.get(f)) for f in fields]
    placeholders = ", ".join("?" for _ in fields)
    sql = f"INSERT INTO ticks ({', '.join(fields)}) VALUES ({placeholders})"
    with _maybe_conn(conn) as c:
        c.execute(sql, vals)


def insert_alert(row: Mapping[str, Any], conn: sqlite3.Connection | None = None) -> None:
    """Append one fired live (composite/temporal) alert to ``alerts``."""
    fields = ["ts", "symbol", "instrument_token", "composite", "message"]
    vals = [_as_iso(row.get(f)) for f in fields]
    placeholders = ", ".join("?" for _ in fields)
    sql = f"INSERT INTO alerts ({', '.join(fields)}, alert_type) VALUES ({placeholders}, 'live')"
    with _maybe_conn(conn) as c:
        c.execute(sql, vals)


def insert_bid_stack_alert(
    row: Mapping[str, Any], conn: sqlite3.Connection | None = None
) -> None:
    """Append one fired bid-stack evaluation to ``alerts`` (the audit trail).

    Logged for EVERY fired eval regardless of notification cooldown, so the full
    history is reviewable. alert_type defaults to 'bid_stack'.
    """
    fields = ["ts", "symbol", "instrument_token", "message", "severity",
              "qty_ratio", "bidder_ratio", "is_thin", "demand_not_transacting",
              "stack_tag"]
    vals = [_as_iso(row.get(f)) for f in fields]
    placeholders = ", ".join("?" for _ in fields)
    sql = (f"INSERT INTO alerts ({', '.join(fields)}, alert_type) "
           f"VALUES ({placeholders}, ?)")
    with _maybe_conn(conn) as c:
        c.execute(sql, vals + [row.get("alert_type", "bid_stack")])


def get_candles(symbol: str, conn: sqlite3.Connection | None = None) -> pd.DataFrame:
    """Return all stored candles for one symbol, ascending by date."""
    with _maybe_conn(conn) as c:
        return pd.read_sql_query(
            "SELECT * FROM candles WHERE symbol = ? ORDER BY date",
            c, params=(symbol,),
        )


def get_watchlist(d: str | date, conn: sqlite3.Connection | None = None) -> pd.DataFrame:
    """Return the ranked score rows for a date (the day's watchlist)."""
    iso = _as_iso(d)
    with _maybe_conn(conn) as c:
        return pd.read_sql_query(
            "SELECT * FROM scores WHERE date = ? ORDER BY rank",
            c, params=(iso,),
        )


def latest_candle_date(conn: sqlite3.Connection | None = None) -> str | None:
    """Most recent date present in ``candles`` (ISO string), or None if empty."""
    with _maybe_conn(conn) as c:
        cur = c.execute("SELECT MAX(date) AS d FROM candles")
        row = cur.fetchone()
        return row["d"] if row and row["d"] else None


# ---------------------------------------------------------------------------
# Brain state store (BRAIN_MVP, Phase 1)
#
# Storage + audit only — no state-machine policy here (which transitions are
# legal, when to decay, etc. live in the brain/ engines). These helpers just
# read/write stock_state and append to the state_transitions audit trail.
# EOD and live evidence are stored in separate columns and never merged.
# ---------------------------------------------------------------------------

BRAIN_STATES = ("CANDIDATE", "WATCHING", "FLAGGED", "COOLING", "EXPIRED")

_STATE_FIELDS = [
    "symbol", "state", "confidence", "eod_score", "eod_signature_json",
    "live_last_confirm_ts", "live_evidence_json", "entered_state_ts",
    "last_update_ts", "days_in_state", "decay_clock", "structural_json",
]


def _coerce_state_val(col: str, val: Any) -> Any:
    """Serialize dict/list values destined for a *_json column to a JSON string."""
    if col.endswith("_json") and val is not None and not isinstance(val, str):
        return json.dumps(val)
    return val


def get_state(symbol: str, conn: sqlite3.Connection | None = None) -> dict | None:
    """Return the lifecycle row for one symbol as a dict, or None if absent."""
    with _maybe_conn(conn) as c:
        row = c.execute(
            "SELECT * FROM stock_state WHERE symbol = ?", (symbol,)
        ).fetchone()
        return dict(row) if row else None


def upsert_state(row: Mapping[str, Any], conn: sqlite3.Connection | None = None) -> None:
    """Insert/update a stock_state row from any subset of its columns.

    Only the columns present in ``row`` are written; existing columns are left
    untouched on update (so you can patch confidence or live evidence without
    disturbing the EOD evidence). Does NOT touch the audit trail or change state
    bookkeeping — use ``transition`` for state changes. ``*_json`` columns accept
    a dict/list and are serialized automatically.
    """
    cols = [k for k in _STATE_FIELDS if k in row]
    if "symbol" not in cols:
        raise ValueError("upsert_state requires a 'symbol'")
    symbol = row["symbol"]
    with _maybe_conn(conn) as c:
        exists = c.execute(
            "SELECT 1 FROM stock_state WHERE symbol = ?", (symbol,)
        ).fetchone()
        if exists:
            # UPDATE only the provided columns — a partial patch must not disturb
            # (or NULL-violate) columns it doesn't mention, e.g. the NOT NULL state.
            set_cols = [col for col in cols if col != "symbol"]
            if not set_cols:
                return
            assignments = ", ".join(f"{col} = ?" for col in set_cols)
            vals = [_coerce_state_val(col, row[col]) for col in set_cols] + [symbol]
            c.execute(f"UPDATE stock_state SET {assignments} WHERE symbol = ?", vals)
        else:
            vals = [_coerce_state_val(col, row[col]) for col in cols]
            placeholders = ", ".join("?" for _ in cols)
            c.execute(
                f"INSERT INTO stock_state ({', '.join(cols)}) VALUES ({placeholders})",
                vals,
            )


def all_in_state(state: str, conn: sqlite3.Connection | None = None) -> list[dict]:
    """All stocks currently in ``state``, highest confidence first."""
    with _maybe_conn(conn) as c:
        rows = c.execute(
            "SELECT * FROM stock_state WHERE state = ? ORDER BY confidence DESC",
            (state,),
        ).fetchall()
        return [dict(r) for r in rows]


def transition(
    symbol: str,
    new_state: str,
    reason: str,
    *,
    confidence: float | None = None,
    conn: sqlite3.Connection | None = None,
    now: int | None = None,
) -> dict:
    """Move a stock to ``new_state`` and append an audit row. The ONLY way state
    changes.

    Resets entered_state_ts / days_in_state / decay_clock for the new state and
    stamps last_update_ts. Confidence carries over from the current row unless an
    explicit ``confidence`` is given. ``now`` (epoch seconds) is injectable for
    deterministic tests. Returns the updated state dict.
    """
    if new_state not in BRAIN_STATES:
        raise ValueError(f"unknown brain state: {new_state!r}")
    ts = int(time.time()) if now is None else int(now)
    with _maybe_conn(conn) as c:
        current = get_state(symbol, c)
        from_state = current["state"] if current else None
        conf = (
            confidence if confidence is not None
            else (current["confidence"] if current else 0.0)
        )
        upsert_state(
            {
                "symbol": symbol, "state": new_state, "confidence": conf,
                "entered_state_ts": ts, "last_update_ts": ts,
                "days_in_state": 0, "decay_clock": 0,
            },
            c,
        )
        c.execute(
            "INSERT INTO state_transitions "
            "(symbol, from_state, to_state, reason, confidence, ts) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (symbol, from_state, new_state, reason, conf, ts),
        )
        return get_state(symbol, c)


def get_transitions(
    symbol: str | None = None,
    conn: sqlite3.Connection | None = None,
    limit: int = 200,
) -> list[dict]:
    """Audit trail (newest first); all symbols if ``symbol`` is None."""
    with _maybe_conn(conn) as c:
        if symbol:
            rows = c.execute(
                "SELECT * FROM state_transitions WHERE symbol = ? "
                "ORDER BY id DESC LIMIT ?", (symbol, limit),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM state_transitions ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Structural / shareholding store (STRUCTURAL_MVP, Phase 1)
# ---------------------------------------------------------------------------

_SHAREHOLDING_FIELDS = [
    "symbol", "quarter", "promoter_pct", "promoter_pledge_pct", "fii_pct",
    "dii_pct", "public_pct", "n_public_shareholders", "free_float_pct",
    "source", "fetched_ts",
]


def upsert_shareholding(row: Mapping[str, Any], conn: sqlite3.Connection | None = None) -> None:
    """Insert/replace one quarterly shareholding row (PK symbol, quarter)."""
    cols = [c for c in _SHAREHOLDING_FIELDS if c in row]
    if "symbol" not in cols or "quarter" not in cols:
        raise ValueError("shareholding row needs 'symbol' and 'quarter'")
    placeholders = ", ".join("?" for _ in cols)
    updates = ", ".join(f"{c}=excluded.{c}" for c in cols
                        if c not in ("symbol", "quarter"))
    sql = f"INSERT INTO shareholding ({', '.join(cols)}) VALUES ({placeholders})"
    if updates:
        sql += f" ON CONFLICT(symbol, quarter) DO UPDATE SET {updates}"
    with _maybe_conn(conn) as c:
        c.execute(sql, [row[col] for col in cols])


def get_shareholding(symbol: str, conn: sqlite3.Connection | None = None) -> list[dict]:
    """All stored quarters for a symbol, oldest-first."""
    with _maybe_conn(conn) as c:
        rows = c.execute(
            "SELECT * FROM shareholding WHERE symbol = ? ORDER BY quarter", (symbol,)
        ).fetchall()
        return [dict(r) for r in rows]


def latest_shareholding_quarter(conn: sqlite3.Connection | None = None) -> str | None:
    with _maybe_conn(conn) as c:
        row = c.execute("SELECT MAX(quarter) AS q FROM shareholding").fetchone()
        return row["q"] if row and row["q"] else None


def shareholding_symbols(conn: sqlite3.Connection | None = None) -> list[str]:
    with _maybe_conn(conn) as c:
        return [r[0] for r in c.execute(
            "SELECT DISTINCT symbol FROM shareholding ORDER BY symbol").fetchall()]


def insert_corp_event(row: Mapping[str, Any], conn: sqlite3.Connection | None = None) -> bool:
    """Append one corporate event (deduped). True if a new row was written."""
    fields = ["symbol", "event_date", "category", "headline", "url", "source", "fetched_ts"]
    cols = [f for f in fields if f in row]
    placeholders = ", ".join("?" for _ in cols)
    sql = f"INSERT OR IGNORE INTO corp_events ({', '.join(cols)}) VALUES ({placeholders})"
    with _maybe_conn(conn) as c:
        return c.execute(sql, [row[col] for col in cols]).rowcount > 0


def insert_deal(row: Mapping[str, Any], conn: sqlite3.Connection | None = None) -> bool:
    """Append one bulk/block deal (deduped). True if a new row was written."""
    fields = ["symbol", "deal_date", "deal_type", "client_name", "qty", "price",
              "source", "fetched_ts"]
    cols = [f for f in fields if f in row]
    placeholders = ", ".join("?" for _ in cols)
    sql = f"INSERT OR IGNORE INTO bulk_block_deals ({', '.join(cols)}) VALUES ({placeholders})"
    with _maybe_conn(conn) as c:
        return c.execute(sql, [row[col] for col in cols]).rowcount > 0


def get_corp_events(symbol: str, conn: sqlite3.Connection | None = None) -> list[dict]:
    with _maybe_conn(conn) as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM corp_events WHERE symbol = ? ORDER BY event_date DESC",
            (symbol,)).fetchall()]


def get_deals(symbol: str, conn: sqlite3.Connection | None = None) -> list[dict]:
    with _maybe_conn(conn) as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM bulk_block_deals WHERE symbol = ? ORDER BY deal_date DESC",
            (symbol,)).fetchall()]


if __name__ == "__main__":
    init_db()
    print(f"Initialized schema at {DB_PATH}")
    with connect() as conn:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        print("Tables:", ", ".join(r["name"] for r in tables))
