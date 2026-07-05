"""
test_obi.py — unit tests for live depth signals + live composite (synthetic).

No Kite, no network: hand-built `full`-mode depth payloads with known answers.
Run:
    pytest test_obi.py
    python test_obi.py
"""

from __future__ import annotations

import math

import alerts
import db
import obi


def _level(price, quantity, orders):
    return {"price": price, "quantity": quantity, "orders": orders}


def _depth(buy, sell):
    """buy/sell are lists of (qty, orders); prices are filler."""
    return {
        "buy": [_level(100 - i, q, o) for i, (q, o) in enumerate(buy)],
        "sell": [_level(101 + i, q, o) for i, (q, o) in enumerate(sell)],
    }


def test_obi_balanced_is_zero():
    d = _depth([(100, 5), (50, 3)], [(100, 5), (50, 3)])
    assert obi.order_book_imbalance(d) == 0.0


def test_obi_bid_heavy_positive():
    # bid qty 300 vs ask qty 100 -> (300-100)/400 = 0.5
    d = _depth([(200, 4), (100, 2)], [(60, 2), (40, 1)])
    assert math.isclose(obi.order_book_imbalance(d), 0.5, abs_tol=1e-9)


def test_bidder_divergence_uses_order_counts_not_qty():
    # Quantities are equal (imbalance 0), but the bid side is a stack of MANY
    # small orders -> bidder_divergence is strongly positive. This is the case
    # raw OBI misses and bidder_div is meant to catch.
    d = _depth([(50, 40), (50, 40)], [(50, 2), (50, 2)])
    assert obi.order_book_imbalance(d) == 0.0
    # bid_orders=80, ask_orders=4 -> (80-4)/84 ≈ 0.9048
    assert obi.bidder_divergence(d) > 0.85


def test_empty_depth_is_zero_not_error():
    assert obi.order_book_imbalance({}) == 0.0
    assert obi.bidder_divergence(None) == 0.0
    assert obi.order_book_imbalance({"buy": [], "sell": []}) == 0.0


def test_depth_features_shape_and_passthrough():
    tick = {
        "instrument_token": 12345,
        "last_price": 250.5,
        "volume_traded": 1_000_000,
        "depth": _depth([(200, 10), (100, 5)], [(80, 3), (20, 1)]),
    }
    f = obi.depth_features(tick)
    assert f["instrument_token"] == 12345
    assert f["last_price"] == 250.5
    assert f["volume"] == 1_000_000
    assert f["total_bid_qty"] == 300 and f["total_ask_qty"] == 100
    assert f["bid_orders"] == 15 and f["ask_orders"] == 4
    assert math.isclose(f["obi"], 0.5, abs_tol=1e-9)
    assert f["bidder_div"] > 0  # 15 vs 4 orders


def test_depth_features_no_depth_block_zeros_signals():
    f = obi.depth_features({"instrument_token": 1, "last_price": 10})
    assert f["obi"] == 0.0 and f["bidder_div"] == 0.0
    assert f["total_bid_qty"] == 0 and f["bid_orders"] == 0


def test_live_composite_weights_bidder_div_higher():
    # equal inputs -> composite equals sum of weights * value
    c = alerts.live_composite(0.5, 0.5)
    assert math.isclose(c, 0.5, abs_tol=1e-9)
    # bidder_div dominates: same magnitude, only bidder_div positive
    only_bd = alerts.live_composite(0.0, 1.0)
    only_obi = alerts.live_composite(1.0, 0.0)
    assert only_bd > only_obi  # CORE signal carries more weight


# --------------------------------------------------------------------------
# Temporal depth layer
# --------------------------------------------------------------------------

def _tick(token, bid, sell, last=100.0, vol=0):
    """bid/sell are lists of (qty, orders)."""
    return {"instrument_token": token, "last_price": last,
            "volume_traded": vol, "depth": _depth(bid, sell)}


def test_persistence_fraction():
    assert obi.persistence([0.5, 0.5, -0.5, 0.0], eps=0.1) == 0.5
    assert obi.persistence([], eps=0.1) == 0.0
    assert obi.persistence([0.2, 0.2, 0.2], eps=0.1) == 1.0


def test_churn_ratio():
    assert obi.churn_ratio([100, 100, 100]) == 0.0          # stable -> no flicker
    assert math.isclose(obi.churn_ratio([10, 30]), 1.0)     # md20/mean20
    assert math.isclose(obi.churn_ratio([100, 0, 100, 0]), 2.0)
    assert obi.churn_ratio([5]) == 0.0                       # too short


def test_max_withdrawal():
    assert math.isclose(obi.max_withdrawal([100, 100, 40]), 0.6)
    assert obi.max_withdrawal([10, 20, 30]) == 0.0           # only growth
    assert math.isclose(obi.max_withdrawal([100, 10, 50]), 0.9)


def _feed(tracker, ticks):
    tf = None
    for t in ticks:
        tf = tracker.update(obi.depth_features(t))
    return tf


def test_stack_then_pull_flagged():
    # 8 ticks with a stacked bid wall, then the wall is yanked in one tick
    tr = alerts.TemporalDepthTracker(window=20)
    stacked = [_tick(1, [(500, 20), (500, 20)], [(100, 3), (100, 2)]) for _ in range(8)]
    pull = _tick(1, [(20, 1)], [(100, 3), (100, 2)])
    tf = _feed(tr, stacked + [pull])
    assert tf["bidder_div_persistence"] >= 0.6
    assert tf["max_bid_withdrawal"] >= 0.5
    assert "stack_then_pull" in alerts.temporal_verdict(tf)


def test_order_flicker_flagged():
    # bid order COUNT oscillates hard while quantity stays flat (add/cancel)
    tr = alerts.TemporalDepthTracker(window=20)
    ticks = []
    for i in range(8):
        orders = 20 if i % 2 == 0 else 2
        ticks.append(_tick(1, [(500, orders), (500, orders)], [(100, 3), (100, 2)]))
    tf = _feed(tr, ticks)
    flags = alerts.temporal_verdict(tf)
    assert "order_flicker" in flags
    assert "stack_then_pull" not in flags  # no sustained one-sidedness or pull


def test_stable_book_no_flags():
    tr = alerts.TemporalDepthTracker(window=20)
    ticks = [_tick(1, [(300, 10), (200, 5)], [(300, 10), (200, 5)]) for _ in range(8)]
    tf = _feed(tr, ticks)
    assert alerts.temporal_verdict(tf) == []


def test_temporal_needs_minimum_history():
    # the spoof pattern in only 3 ticks must NOT flag (too little history)
    tr = alerts.TemporalDepthTracker(window=20)
    ticks = [_tick(1, [(500, 20)], [(100, 3)]),
             _tick(1, [(500, 20)], [(100, 3)]),
             _tick(1, [(20, 1)], [(100, 3)])]
    tf = _feed(tr, ticks)
    assert tf["n"] < alerts.MIN_TEMPORAL_TICKS
    assert alerts.temporal_verdict(tf) == []


def test_process_tick_temporal_alert_end_to_end():
    conn = db.connect(":memory:")
    db.init_db(conn)
    tr = alerts.TemporalDepthTracker(window=20)
    summary = None
    stacked = [_tick(1, [(500, 20), (500, 20)], [(100, 3), (100, 2)]) for _ in range(8)]
    pull = _tick(1, [(20, 1)], [(100, 3), (100, 2)])
    for t in stacked + [pull]:
        summary = alerts.process_tick(t, "SPOOFY", conn, tracker=tr)
    conn.commit()

    assert summary["alerted"] is True
    assert "stack_then_pull" in summary["temporal_flags"]
    # every tick logged, with the temporal column populated on the pull tick
    assert conn.execute("SELECT COUNT(*) FROM ticks").fetchone()[0] == 9
    flagged = conn.execute(
        "SELECT temporal_flags FROM ticks WHERE temporal_flags IS NOT NULL"
    ).fetchall()
    assert any("stack_then_pull" in r[0] for r in flagged)
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] >= 1


def test_process_tick_without_tracker_is_snapshot_only():
    # backward-compatible: no tracker -> no temporal flags, snapshot alert only
    conn = db.connect(":memory:")
    db.init_db(conn)
    t = _tick(1, [(800, 30), (200, 25)], [(80, 2), (40, 1)])  # bid-heavy
    s = alerts.process_tick(t, "X", conn, threshold=0.4)
    assert s["temporal_flags"] == []
    assert s["temporal"] is None
    assert s["alerted"] is True  # snapshot composite still fires


def test_alert_cooldown_rate_limits_composite():
    clock = [1000.0]
    cd = alerts.AlertCooldown(seconds=60, clock=lambda: clock[0])
    conn = db.connect(":memory:"); db.init_db(conn)
    tick = _tick(1, [(800, 30), (200, 25)], [(80, 2), (40, 1)])  # bid-heavy, composite high

    s1 = alerts.process_tick(tick, "X", conn, threshold=0.4, cooldown=cd)
    assert s1["alerted"] is True
    s2 = alerts.process_tick(tick, "X", conn, threshold=0.4, cooldown=cd)  # same second
    assert s2["alerted"] is False                      # suppressed within window
    clock[0] += 61
    s3 = alerts.process_tick(tick, "X", conn, threshold=0.4, cooldown=cd)
    assert s3["alerted"] is True                        # window elapsed
    conn.commit()
    # only two alerts written, but all three ticks logged
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM ticks").fetchone()[0] == 3


def test_cooldown_does_not_suppress_distinct_temporal_flag():
    clock = [1000.0]
    cd = alerts.AlertCooldown(seconds=300, clock=lambda: clock[0])  # long composite cooldown
    conn = db.connect(":memory:"); db.init_db(conn)
    tr = alerts.TemporalDepthTracker()
    stacked = [_tick(1, [(500, 20), (500, 20)], [(100, 3), (100, 2)]) for _ in range(8)]
    pull = _tick(1, [(20, 1)], [(100, 3), (100, 2)])

    fired = 0
    for tk in stacked:
        if alerts.process_tick(tk, "S", conn, tracker=tr, cooldown=cd)["alerted"]:
            fired += 1
    assert fired == 1   # composite fires once, then on cooldown for the rest

    # the pull produces stack_then_pull — a DIFFERENT reason key, so even though
    # composite is still on cooldown, this distinct flag alerts.
    s = alerts.process_tick(pull, "S", conn, tracker=tr, cooldown=cd)
    assert "stack_then_pull" in s["temporal_flags"]
    assert s["alerted"] is True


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
