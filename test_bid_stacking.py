"""
test_bid_stacking.py — detector + liquidity context (BID_STACKING_ALERT_MVP P1).

Pure-function tests for the three-leg firing logic and the liquidity provider.
Run:
    pytest test_bid_stacking.py
    python test_bid_stacking.py
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

import bid_stacking as bs
import db
from liquidity_ctx import LiquidityProvider


@dataclass
class FakeLiq:
    is_thin: bool = True
    recent_executed_qty: float = 0.0
    symbol: str = "X"


def _depth(bid, sell):
    """bid/sell: lists of (qty, orders)."""
    return {"instrument_token": 1, "last_price": 100.0, "volume_traded": 0,
            "depth": {"buy": [{"quantity": q, "orders": o} for q, o in bid],
                      "sell": [{"quantity": q, "orders": o} for q, o in sell]}}


# ---------------- aggregate_depth ----------------

def test_aggregate_depth():
    snap = bs.aggregate_depth(_depth([(500, 20), (300, 10)], [(100, 3), (50, 2)]))
    assert snap.bid_qty == 800 and snap.ask_qty == 150
    assert snap.bid_orders == 30 and snap.ask_orders == 5


# ---------------- assess_bid_stacking: firing legs ----------------

def test_fires_when_all_three_legs_hold():
    # bid 800 vs ask 150 (5.3x), bidders 30 vs 5 (6x), thin
    snap = bs.aggregate_depth(_depth([(500, 20), (300, 10)], [(100, 3), (50, 2)]))
    res = bs.assess_bid_stacking(snap, FakeLiq(is_thin=True, recent_executed_qty=10_000))
    assert res.fired is True
    assert res.qty_ratio >= 3.0 and res.bidder_ratio >= 2.5
    assert res.severity > 0


def test_does_not_fire_on_liquid_name():
    # identical lopsided book, but NOT thin -> must not fire (ordinary demand)
    snap = bs.aggregate_depth(_depth([(500, 20), (300, 10)], [(100, 3), (50, 2)]))
    res = bs.assess_bid_stacking(snap, FakeLiq(is_thin=False, recent_executed_qty=10_000))
    assert res.fired is False
    assert "thin" in res.reason


def test_does_not_fire_when_qty_ratio_too_low():
    # bidders skewed but qty only ~2x -> qty leg fails
    snap = bs.aggregate_depth(_depth([(180, 30)], [(100, 5)]))
    res = bs.assess_bid_stacking(snap, FakeLiq(is_thin=True))
    assert res.fired is False
    assert "qty" in res.reason


def test_does_not_fire_when_bidder_ratio_too_low():
    # qty skewed 5x but only ~1.5x bidders -> bidder leg fails (few big orders)
    snap = bs.aggregate_depth(_depth([(1000, 6)], [(200, 4)]))
    res = bs.assess_bid_stacking(snap, FakeLiq(is_thin=True))
    assert res.fired is False
    assert "bidders" in res.reason


def test_severity_boost_when_not_transacting():
    snap = bs.aggregate_depth(_depth([(500, 20), (300, 10)], [(100, 3), (50, 2)]))
    transacting = bs.assess_bid_stacking(snap, FakeLiq(True, recent_executed_qty=10_000))
    stale = bs.assess_bid_stacking(snap, FakeLiq(True, recent_executed_qty=0))
    assert stale.demand_not_transacting is True
    assert transacting.demand_not_transacting is False
    assert stale.severity > transacting.severity   # boosted


def test_one_sided_book_uses_sentinel_not_inf():
    snap = bs.aggregate_depth(_depth([(500, 20)], []))   # no asks
    res = bs.assess_bid_stacking(snap, FakeLiq(is_thin=True))
    assert res.fired is True
    assert res.qty_ratio == bs._RATIO_CAP        # finite sentinel, not inf
    assert res.severity == res.severity          # not NaN


def test_result_carries_symbol():
    snap = bs.aggregate_depth(_depth([(500, 20), (300, 10)], [(100, 3), (50, 2)]))
    res = bs.assess_bid_stacking(snap, FakeLiq(is_thin=True, symbol="EMAMILTD"))
    assert res.symbol == "EMAMILTD"


# ---------------- liquidity provider ----------------

def _seed_candles(conn, symbol, rows):
    df = pd.DataFrame([
        {"symbol": symbol, "date": f"2026-06-{1+i:02d}", "close": c, "volume": v}
        for i, (c, v) in enumerate(rows)
    ])
    db.insert_candles(df, conn)


def test_adv_turnover_and_thin_classification():
    conn = db.connect(":memory:"); db.init_db(conn)
    # thin name: close 100 * vol 1000 = 1e5/day << 50L
    _seed_candles(conn, "THIN", [(100, 1000)] * 5)
    # liquid name: 100 * 1_000_000 = 1e8/day >> 50L
    _seed_candles(conn, "LIQUID", [(100, 1_000_000)] * 5)
    lp = LiquidityProvider()
    assert lp.adv_turnover("THIN", conn) == 100_000.0
    assert lp.context("THIN", conn).is_thin is True
    assert lp.context("LIQUID", conn).is_thin is False


def test_recent_executed_qty_rolling_window():
    lp = LiquidityProvider(window_s=60)
    lp.observe("X", ts=0, volume_traded=1000)
    lp.observe("X", ts=30, volume_traded=1500)
    assert lp.recent_executed_qty("X") == 500          # 1500 - 1000
    lp.observe("X", ts=70, volume_traded=2000)          # ts=0 now outside 60s window
    assert lp.recent_executed_qty("X") == 500          # 2000 - 1500 (oldest pruned)


def test_recent_executed_qty_empty_is_zero():
    lp = LiquidityProvider()
    assert lp.recent_executed_qty("NOPE") == 0.0


def test_context_bundles_everything():
    conn = db.connect(":memory:"); db.init_db(conn)
    _seed_candles(conn, "THIN", [(100, 1000)] * 5)
    lp = LiquidityProvider()
    lp.observe("THIN", ts=0, volume_traded=100)
    lp.observe("THIN", ts=10, volume_traded=180)
    ctx = lp.context("THIN", conn)
    assert ctx.symbol == "THIN" and ctx.is_thin is True
    assert ctx.recent_executed_qty == 80
    assert ctx.adv_turnover == 100_000.0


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
