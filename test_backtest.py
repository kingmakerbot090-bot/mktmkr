"""
test_backtest.py — unit tests for the backtest replay/evaluate core (synthetic).

No network, no Kite: hand-built histories with a known accumulation pattern.
Run:
    pytest test_backtest.py
    python test_backtest.py
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pandas as pd

import backtest


def _history(manipulated: bool, n: int = 150, event_idx: int = 120) -> pd.DataFrame:
    start = date(2026, 1, 1)
    recs = []
    for i in range(n):
        dt = start + timedelta(days=i)
        vol = 100_000 + int(8_000 * math.sin(i / 3.0))
        deliv = 35.0 + 3.0 * math.sin(i / 5.0)
        price = 100.0
        if manipulated and 90 <= i < event_idx:
            vol = 420_000 + int(20_000 * math.sin(i / 2.0))
            deliv = 45.0 + (i - 90) * 0.8
        if manipulated and i >= event_idx:
            price = 100.0 * (1.0 + 0.04 * (i - event_idx + 1))
        recs.append({
            "symbol": "X", "date": dt.strftime("%Y-%m-%d"),
            "open": price, "high": price, "low": price, "close": price,
            "volume": vol, "delivery_pct": round(deliv, 2),
        })
    return pd.DataFrame(recs)


EVENT = (date(2026, 1, 1) + timedelta(days=120)).strftime("%Y-%m-%d")


def test_manipulated_case_is_flagged_pre_event():
    cdf = _history(manipulated=True)
    res = backtest.evaluate_case(cdf, EVENT, threshold=2.5, lookback_days=60)
    assert res["flagged_pre"] is True
    assert res["first_flag_date"] is not None
    # the flag must land strictly before the event date
    assert pd.to_datetime(res["first_flag_date"]) < pd.to_datetime(EVENT)
    assert res["lead_trading_days"] and res["lead_trading_days"] > 0
    # the planted run-up should be detected as a positive realized move
    assert res["runup_pct"] is not None and res["runup_pct"] > 0


def test_control_case_not_flagged():
    # A clean stock's z-score noise peaks well under a ~2.5 cut; the manipulated
    # case clears it by a mile (see test above) — that's the discrimination.
    cdf = _history(manipulated=False)
    res = backtest.evaluate_case(cdf, EVENT, threshold=2.5, lookback_days=60)
    assert res["flagged_pre"] is False
    assert res["first_flag_date"] is None


def test_replay_is_point_in_time_no_lookahead():
    # Truncating future rows must not change any earlier row's composite.
    cdf = _history(manipulated=True)
    full = backtest.replay(cdf)
    truncated = backtest.replay(cdf.iloc[:100].copy())
    merged = full.iloc[:100][["date", "composite"]].reset_index(drop=True)
    other = truncated[["date", "composite"]].reset_index(drop=True)
    pd.testing.assert_frame_equal(
        merged.fillna(0.0), other.fillna(0.0), check_exact=False, atol=1e-12
    )


def test_lookback_window_excludes_old_flags():
    # A flag that sits before the lookback window should NOT count for this event.
    cdf = _history(manipulated=True)  # accumulation is at days 90..119
    # event far in the future so the (still-present) accumulation flags fall
    # outside a short lookback window
    far_event = (date(2026, 1, 1) + timedelta(days=149)).strftime("%Y-%m-%d")
    res = backtest.evaluate_case(cdf, far_event, threshold=2.5, lookback_days=10)
    assert res["flagged_pre"] is False


def test_higher_threshold_can_suppress_flag():
    cdf = _history(manipulated=True)
    low = backtest.evaluate_case(cdf, EVENT, threshold=1.0, lookback_days=60)
    high = backtest.evaluate_case(cdf, EVENT, threshold=99.0, lookback_days=60)
    assert low["flagged_pre"] is True
    assert high["flagged_pre"] is False


def _run_all() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    raise SystemExit(_run_all())
