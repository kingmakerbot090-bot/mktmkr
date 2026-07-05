"""
universe.py — resolve NSE symbols to Kite instrument tokens (cached).

KiteTicker subscribes by numeric `instrument_token`, but our EOD pipeline works
in symbols. This module bridges the two: it pulls Kite's NSE instrument dump
(`kite.instruments("NSE")`), caches a trimmed copy to disk, and builds a
symbol → token map for the cash-segment equities we care about.

The instrument dump changes infrequently (new listings, the odd symbol change),
so we cache it and only refresh on demand.

Public API:
    load_instruments(kite, refresh=False) -> list[dict]   # fetch needs Kite
    build_token_map(instruments, symbols) -> dict[str,int]  # pure
    resolve_tokens(kite, symbols, refresh=False) -> dict[str,int]
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any, Iterable, Mapping

import pandas as pd

CACHE = Path(__file__).parent / ".instruments_nse.json"

# NSE publishes index constituents as CSVs (Company Name, Industry, Symbol, ...).
# Midcap 150 + Smallcap 250 = the standard NSE mid + small-cap universe (400).
_INDEX_BASE = "https://archives.nseindia.com/content/indices/"
MIDSMALL_INDEX_FILES = ("ind_niftymidcap150list.csv", "ind_niftysmallcap250list.csv")

# Fields we keep from the (large) raw instrument dump.
_KEEP = ("tradingsymbol", "instrument_token", "instrument_type", "segment", "name")


def _trim(raw: Iterable[Mapping[str, Any]]) -> list[dict]:
    """Keep only the fields we need (and make it JSON-serializable)."""
    return [{k: row.get(k) for k in _KEEP} for row in raw]


def load_instruments(kite, refresh: bool = False) -> list[dict]:
    """Return the trimmed NSE instrument list, from cache or a fresh Kite pull.

    The Kite call (`kite.instruments`) is the first thing here that needs a live
    token — auth happens upstream when you obtain ``kite``. Pass refresh=True to
    bypass the cache (e.g. a newly listed symbol isn't resolving).
    """
    if not refresh and CACHE.exists():
        try:
            return json.loads(CACHE.read_text())
        except (json.JSONDecodeError, OSError):
            pass  # corrupt cache — refetch

    instruments = _trim(kite.instruments("NSE"))
    try:
        CACHE.write_text(json.dumps(instruments))
    except OSError:
        pass  # caching is best-effort
    return instruments


def build_token_map(
    instruments: Iterable[Mapping[str, Any]],
    symbols: Iterable[str],
    instrument_type: str = "EQ",
) -> dict[str, int]:
    """Map requested symbols → instrument_token for the given type. Pure.

    Symbol matching is case-insensitive on tradingsymbol. Only ``instrument_type``
    rows (default cash equities) are considered, so an 'EQ' symbol never
    accidentally resolves to a derivative token.
    """
    wanted = {s.strip().upper() for s in symbols}
    out: dict[str, int] = {}
    for row in instruments:
        if row.get("instrument_type") != instrument_type:
            continue
        sym = str(row.get("tradingsymbol", "")).strip().upper()
        if sym in wanted and row.get("instrument_token") is not None:
            out[sym] = int(row["instrument_token"])
    return out


def index_constituents(filename: str, session=None) -> list[str]:
    """Symbols of one NSE index constituent CSV (e.g. midcap150). NSE-only."""
    from bhavcopy import _new_session  # reuse the browser-like NSE session

    sess = session or _new_session()
    resp = sess.get(_INDEX_BASE + filename, timeout=20)
    resp.raise_for_status()
    df = pd.read_csv(io.StringIO(resp.text))
    return [str(s).strip().upper() for s in df["Symbol"].dropna()]


def midsmall_cap_universe(
    index_files: Iterable[str] = MIDSMALL_INDEX_FILES,
) -> list[str]:
    """The combined NSE mid + small-cap symbol list (deduped, order-preserved).

    Sourced from NSE index CSVs — no Kite token needed. Constituents change
    quarterly, so this fetches fresh each call (it's only two small files).
    """
    from bhavcopy import _new_session

    sess = _new_session()
    seen: set[str] = set()
    out: list[str] = []
    for fname in index_files:
        for sym in index_constituents(fname, sess):
            if sym not in seen:
                seen.add(sym)
                out.append(sym)
    return out


def resolve_tokens(
    kite, symbols: Iterable[str], refresh: bool = False
) -> dict[str, int]:
    """Resolve symbols → tokens, warning about any that don't map.

    Returns only the symbols that resolved. Unresolved symbols (delisted,
    renamed, non-EQ) are printed so the caller knows what got dropped from the
    stream rather than silently subscribing to fewer names.
    """
    symbols = list(symbols)
    instruments = load_instruments(kite, refresh=refresh)
    token_map = build_token_map(instruments, symbols)

    missing = [s for s in symbols if s.strip().upper() not in token_map]
    if missing:
        print(f"[universe] unresolved symbols (skipped): {', '.join(missing)}")
    return token_map
