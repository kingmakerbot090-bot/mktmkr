"""
test_bid_stack_agent.py — bid-stack tick-path wiring + cooldown (Phase 2).

Replays synthetic ticks through BidStackDetector against an in-memory db and
verifies: every fired eval is logged to the alerts table (audit), notifications
fire ONCE per event (not per tick) via the per-symbol cooldown, escalation
re-fires early, liquid names don't fire. Run:
    pytest test_bid_stack_agent.py
    python test_bid_stack_agent.py
"""

from __future__ import annotations

import pandas as pd

import db
from bid_stack_agent import BidStackDetector
from liquidity_ctx import LiquidityProvider
from notify import CallbackNotifier, ConsoleNotifier, MultiNotifier


def _depth(bid, sell, volume_traded=0):
    return {"instrument_token": 1, "last_price": 100.0, "volume_traded": volume_traded,
            "depth": {"buy": [{"quantity": q, "orders": o} for q, o in bid],
                      "sell": [{"quantity": q, "orders": o} for q, o in sell]}}


def _seed(conn, symbol, close, volume, n=5):
    df = pd.DataFrame([{"symbol": symbol, "date": f"2026-06-{1+i:02d}",
                        "close": close, "volume": volume} for i in range(n)])
    db.insert_candles(df, conn)


def _setup():
    conn = db.connect(":memory:"); db.init_db(conn)
    _seed(conn, "THIN", close=100, volume=1000)         # turnover 1e5 -> thin
    _seed(conn, "LIQUID", close=100, volume=1_000_000)  # turnover 1e8 -> not thin
    return conn


def _count(conn, symbol):
    return conn.execute(
        "SELECT COUNT(*) FROM alerts WHERE alert_type='bid_stack' AND symbol=?",
        (symbol,)).fetchone()[0]


STACK = _depth([(500, 20), (300, 10)], [(100, 3), (50, 2)])  # 5.3x qty, 6x bidders


def test_logs_every_eval_but_notifies_once_per_event():
    conn = _setup()
    det = BidStackDetector(LiquidityProvider(), cooldown_s=120)
    notified = []
    for t in (0, 10, 20, 30, 40):  # 5 ticks within the cooldown window
        det.process_tick(STACK, "THIN", conn, now=t, on_alert=notified.append)
    conn.commit()
    assert _count(conn, "THIN") == 5      # audit: every fired eval logged
    assert len(notified) == 1             # notification: once per event


def test_cooldown_expiry_allows_new_notification():
    conn = _setup()
    det = BidStackDetector(LiquidityProvider(), cooldown_s=120)
    notified = []
    det.process_tick(STACK, "THIN", conn, now=0, on_alert=notified.append)
    det.process_tick(STACK, "THIN", conn, now=60, on_alert=notified.append)   # suppressed
    det.process_tick(STACK, "THIN", conn, now=200, on_alert=notified.append)  # > 120s later
    assert len(notified) == 2


def test_escalation_refires_within_cooldown():
    conn = _setup()
    det = BidStackDetector(LiquidityProvider(), cooldown_s=120)
    notified = []
    mild = _depth([(400, 15)], [(120, 5)])       # ~3.3x qty, 3.0x bidders -> low sev
    extreme = _depth([(2000, 40)], [(100, 2)])   # ~20x qty, 20x bidders -> high sev
    det.process_tick(mild, "THIN", conn, now=0, on_alert=notified.append)
    det.process_tick(extreme, "THIN", conn, now=5, on_alert=notified.append)  # within cooldown
    assert len(notified) == 2                     # severity jump escalates -> re-fire


def test_liquid_name_never_fires():
    conn = _setup()
    det = BidStackDetector(LiquidityProvider(), cooldown_s=120)
    notified = []
    res, notif = det.process_tick(STACK, "LIQUID", conn, now=0, on_alert=notified.append)
    conn.commit()
    assert res.fired is False
    assert notif is False
    assert _count(conn, "LIQUID") == 0


def test_two_symbols_independent_cooldowns():
    conn = _setup()
    _seed(conn, "THIN2", close=50, volume=2000)   # turnover 1e5 -> thin
    det = BidStackDetector(LiquidityProvider(), cooldown_s=120)
    notified = []
    det.process_tick(STACK, "THIN", conn, now=0, on_alert=lambda r: notified.append(r.symbol))
    det.process_tick(STACK, "THIN2", conn, now=1, on_alert=lambda r: notified.append(r.symbol))
    # both fire once (independent per-symbol cooldown), THIN suppressed on repeat
    det.process_tick(STACK, "THIN", conn, now=2, on_alert=lambda r: notified.append(r.symbol))
    assert sorted(notified) == ["THIN", "THIN2"]


def test_not_transacting_flag_recorded():
    conn = _setup()
    det = BidStackDetector(LiquidityProvider(), cooldown_s=120)
    # no volume observed -> executed 0 -> demand_not_transacting True
    det.process_tick(STACK, "THIN", conn, now=0)
    conn.commit()
    row = conn.execute(
        "SELECT severity, qty_ratio, is_thin, demand_not_transacting "
        "FROM alerts WHERE alert_type='bid_stack' AND symbol='THIN'").fetchone()
    assert row["is_thin"] == 1
    assert row["demand_not_transacting"] == 1
    assert row["qty_ratio"] >= 3.0 and row["severity"] > 0


# ---------------- Phase 3: persistence pairing + notifier ----------------

def _resolutions(conn, symbol):
    return conn.execute(
        "SELECT stack_tag, message FROM alerts WHERE alert_type='bid_stack_resolution' "
        "AND symbol=? ORDER BY id", (symbol,)).fetchall()


def test_pairing_persisted_when_stack_holds():
    conn = _setup()
    det = BidStackDetector(LiquidityProvider(), cooldown_s=120, pair_window_s=30)
    det.process_tick(STACK, "THIN", conn, now=0)                 # fire -> open pairing
    det.process_tick(STACK, "THIN", conn, now=15, temporal_flags=[])  # still within window
    det.process_tick(STACK, "THIN", conn, now=40, temporal_flags=[])  # past deadline, no pull
    conn.commit()
    rows = _resolutions(conn, "THIN")
    assert len(rows) == 1 and rows[0]["stack_tag"] == "persisted"


def test_pairing_pulled_when_stack_then_pull_seen():
    conn = _setup()
    det = BidStackDetector(LiquidityProvider(), cooldown_s=120, pair_window_s=30)
    det.process_tick(STACK, "THIN", conn, now=0)                              # fire
    det.process_tick(STACK, "THIN", conn, now=5, temporal_flags=["stack_then_pull"])
    conn.commit()
    rows = _resolutions(conn, "THIN")
    assert len(rows) == 1 and rows[0]["stack_tag"] == "pulled"
    assert "spoof" in rows[0]["message"]


def test_pairing_resolves_only_once():
    conn = _setup()
    det = BidStackDetector(LiquidityProvider(), cooldown_s=120, pair_window_s=30)
    det.process_tick(STACK, "THIN", conn, now=0)
    det.process_tick(STACK, "THIN", conn, now=40, temporal_flags=[])   # -> persisted, clears
    det.process_tick(STACK, "THIN", conn, now=50, temporal_flags=["stack_then_pull"])
    conn.commit()
    # the second pull has no open pairing (already resolved + cooldown suppresses new fire)
    assert len(_resolutions(conn, "THIN")) == 1


def test_resolution_emitted_through_notifier():
    conn = _setup()
    events = []
    det = BidStackDetector(LiquidityProvider(), cooldown_s=120, pair_window_s=30,
                           notifier=CallbackNotifier(events.append))
    det.process_tick(STACK, "THIN", conn, now=0)                       # fire event
    det.process_tick(STACK, "THIN", conn, now=40, temporal_flags=[])   # resolved event
    kinds = [(e["kind"], e.get("tag")) for e in events]
    assert ("fire", None) in kinds
    assert ("resolved", "persisted") in kinds


def test_multinotifier_fans_out_and_survives_bad_sink():
    a, b = [], []
    class Bad:
        def notify(self, e): raise RuntimeError("boom")
    mn = MultiNotifier(CallbackNotifier(a.append), Bad(), CallbackNotifier(b.append))
    mn.notify({"kind": "fire", "symbol": "X", "message": "m"})
    assert len(a) == 1 and len(b) == 1   # good sinks still got it despite Bad raising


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
