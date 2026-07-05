"""
chatter/store.py — SQLite store for social-media mentions (CHATTER_MVP Phase 1).

Adds two tables to the same scanner.db (non-destructive; reuses db.connect so it
inherits WAL + busy timeout):
    mentions        — one row per (source, post, matched symbol)
    mention_counts  — rolling per-symbol per-hour aggregate (count + uniq authors)

Privacy: author identifiers are HASHED (never store raw usernames/PII). Dedupe
is on (source, source_id, symbol) so re-polling a source inserts nothing new,
yet one post matching multiple symbols yields one row per symbol.

This is a separate, lower-trust evidence stream — it has its own init
(init_chatter) and does not touch db.init_db, keeping the chatter layer an
independent add-on.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time

from db import _maybe_conn  # reuse the same optional-connection/transaction helper

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mentions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    source       TEXT    NOT NULL,          -- 'reddit' | 'telegram' | 'x'
    source_id    TEXT    NOT NULL,          -- platform post id (dedupe)
    symbol       TEXT    NOT NULL,          -- matched NSE symbol
    raw_text     TEXT,                      -- the post/comment text
    author_hash  TEXT,                      -- HASHED author, never raw
    posted_ts    INTEGER,                   -- epoch s the post was made
    fetched_ts   INTEGER,                   -- epoch s we ingested it
    url          TEXT,
    UNIQUE(source, source_id, symbol)       -- dedupe key
);
CREATE INDEX IF NOT EXISTS idx_mentions_symbol ON mentions(symbol, posted_ts);
CREATE INDEX IF NOT EXISTS idx_mentions_posted ON mentions(posted_ts);

CREATE TABLE IF NOT EXISTS mention_counts (
    symbol          TEXT    NOT NULL,
    date            TEXT    NOT NULL,        -- 'YYYY-MM-DD' (UTC)
    hour            INTEGER NOT NULL,        -- 0-23 (UTC)
    count           INTEGER DEFAULT 0,
    unique_authors  INTEGER DEFAULT 0,
    PRIMARY KEY (symbol, date, hour)
);
"""

_MENTION_FIELDS = ["source", "source_id", "symbol", "raw_text",
                   "author_hash", "posted_ts", "fetched_ts", "url"]

_AUTHOR_SALT = "chatter-v1"  # static salt: hashes are for dedupe, not reversal


def init_chatter(conn: sqlite3.Connection | None = None) -> None:
    """Create the chatter tables if absent. Non-destructive, idempotent."""
    with _maybe_conn(conn) as c:
        c.executescript(_SCHEMA)


def hash_author(name: object) -> str | None:
    """Stable, non-reversible-enough hash of an author id. None -> None."""
    if name is None:
        return None
    return hashlib.sha256((_AUTHOR_SALT + str(name)).encode()).hexdigest()[:16]


def insert_mention(row: dict, conn: sqlite3.Connection | None = None) -> bool:
    """Insert one mention (deduped). Returns True if a new row was written.

    Privacy: pass a raw ``author`` and it is hashed here and the raw value is
    dropped; or pass ``author_hash`` directly. Raw usernames are never stored.
    ``fetched_ts`` defaults to now. Requires source, source_id, symbol.
    """
    data = dict(row)
    if "author_hash" not in data and "author" in data:
        data["author_hash"] = hash_author(data["author"])
    data.pop("author", None)  # never persist raw author
    data.setdefault("fetched_ts", int(time.time()))

    for req in ("source", "source_id", "symbol"):
        if not data.get(req):
            raise ValueError(f"mention requires '{req}'")

    cols = [f for f in _MENTION_FIELDS if f in data]
    placeholders = ", ".join("?" for _ in cols)
    sql = f"INSERT OR IGNORE INTO mentions ({', '.join(cols)}) VALUES ({placeholders})"
    vals = [data[c] for c in cols]
    with _maybe_conn(conn) as c:
        cur = c.execute(sql, vals)
        return cur.rowcount > 0


def refresh_counts(
    conn: sqlite3.Connection | None = None, since_ts: int | None = None
) -> None:
    """Rebuild the per-symbol/per-hour aggregate from the mentions table.

    Recomputes (not increments) so unique_authors is always correct. Pass
    ``since_ts`` to limit the rebuild to recent posts on a hot path.
    """
    where = "WHERE posted_ts >= ?" if since_ts is not None else ""
    sql = f"""
        INSERT OR REPLACE INTO mention_counts (symbol, date, hour, count, unique_authors)
        SELECT symbol,
               strftime('%Y-%m-%d', posted_ts, 'unixepoch'),
               CAST(strftime('%H', posted_ts, 'unixepoch') AS INTEGER),
               COUNT(*),
               COUNT(DISTINCT author_hash)
        FROM mentions
        {where}
        GROUP BY symbol, 2, 3
    """
    params = (since_ts,) if since_ts is not None else ()
    with _maybe_conn(conn) as c:
        c.execute(sql, params)


def get_mentions(
    symbol: str, limit: int = 50, conn: sqlite3.Connection | None = None
) -> list[dict]:
    """Most recent mentions for a symbol (newest first)."""
    with _maybe_conn(conn) as c:
        rows = c.execute(
            "SELECT * FROM mentions WHERE symbol = ? ORDER BY posted_ts DESC LIMIT ?",
            (symbol, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def get_counts(symbol: str, conn: sqlite3.Connection | None = None) -> list[dict]:
    """Per-hour aggregate rows for a symbol, oldest first."""
    with _maybe_conn(conn) as c:
        rows = c.execute(
            "SELECT * FROM mention_counts WHERE symbol = ? ORDER BY date, hour",
            (symbol,),
        ).fetchall()
        return [dict(r) for r in rows]
