"""
n500/universe.py — Nifty 500 constituents (daily-cached).

Same pattern as the existing midsmall universe loader — reuses
universe.index_constituents to fetch NSE's index CSV, caches the symbol list to
disk keyed by date so we hit NSE at most once per day.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import universe as _uni

_INDEX_FILE = "ind_nifty500list.csv"
_CACHE = Path(__file__).resolve().parent.parent / ".nifty500.json"


def nifty500(refresh: bool = False) -> list[str]:
    """Return the Nifty 500 symbol list, cached per calendar day."""
    today = date.today().isoformat()
    if not refresh and _CACHE.exists():
        try:
            data = json.loads(_CACHE.read_text())
            if data.get("date") == today and data.get("symbols"):
                return data["symbols"]
        except (json.JSONDecodeError, OSError):
            pass
    symbols = sorted(set(_uni.index_constituents(_INDEX_FILE)))
    try:
        _CACHE.write_text(json.dumps({"date": today, "symbols": symbols}))
    except OSError:
        pass
    return symbols
