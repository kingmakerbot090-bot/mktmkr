"""
test_n500.py — N500 momentum scanner: pure legs + turnover conversion + store.

Run:
    pytest test_n500.py
    python test_n500.py
"""

from __future__ import annotations

import db
from n500 import store
from n500.eod_stage import LACS_TO_RS, build_eod_row
from n500_scanner import (RS_20_CRORE, EodRow, ScanHit, apply_momentum,
                          eod_pass, final_hits)

BIG_TURNOVER = RS_20_CRORE + 1  # clears the value floor


# ---------------- eod_pass: the two EOD legs ----------------

def test_spike_pass_above_average():
    # yesterday 150 vs avg of [100,100,100,100,150]=110 -> passes (loose 1.0x)
    row = EodRow("X", [100, 100, 100, 100, 150], BIG_TURNOVER, 50.0)
    hit = eod_pass(row)
    assert hit is not None
    assert abs(hit.vol_avg5 - 110) < 1e-9
    assert abs(hit.spike_ratio - 150 / 110) < 1e-9


def test_spike_strict_equal_fails():
    # flat volume: yesterday == average -> must EXCEED, so no pass
    row = EodRow("X", [100, 100, 100, 100, 100], BIG_TURNOVER, 50.0)
    assert eod_pass(row) is None


def test_multiplier_tightens():
    row = EodRow("X", [100, 100, 100, 100, 150], BIG_TURNOVER, 50.0)  # ratio 1.36
    assert eod_pass(row, multiplier=1.0) is not None
    assert eod_pass(row, multiplier=1.5) is None   # 150 <= 1.5*110=165


def test_value_floor_blocks_below_20cr():
    # spike passes, but turnover just under Rs 20 crore -> filtered
    row = EodRow("X", [100, 100, 100, 100, 150], RS_20_CRORE - 1, 50.0)
    assert eod_pass(row) is None
    row_ok = EodRow("X", [100, 100, 100, 100, 150], RS_20_CRORE, 50.0)
    assert eod_pass(row_ok) is not None   # exactly at floor passes (>=)


def test_insufficient_history_skipped():
    assert eod_pass(EodRow("X", [100, 100, 150], BIG_TURNOVER, 50.0)) is None


def test_zero_average_guarded():
    assert eod_pass(EodRow("X", [0, 0, 0, 0, 0], BIG_TURNOVER, 50.0)) is None


# ---------------- momentum leg ----------------

def test_momentum_strict():
    hit = eod_pass(EodRow("X", [100, 100, 100, 100, 150], BIG_TURNOVER, 50.0))
    assert apply_momentum(hit, 50.5).momentum is True    # LTP > close
    hit2 = eod_pass(EodRow("Y", [100, 100, 100, 100, 150], BIG_TURNOVER, 50.0))
    assert apply_momentum(hit2, 50.0).momentum is False  # equal is NOT momentum


def test_final_hits_filters_and_sorts():
    a = apply_momentum(eod_pass(EodRow("A", [100]*4+[200], BIG_TURNOVER, 10.0)), 11)   # up, ratio~1.67
    b = apply_momentum(eod_pass(EodRow("B", [100]*4+[130], BIG_TURNOVER, 10.0)), 9.9)  # down -> dropped
    c = apply_momentum(eod_pass(EodRow("C", [100]*4+[150], BIG_TURNOVER, 10.0)), 11)   # up, ratio~1.36
    out = final_hits([a, b, c])
    assert [h.symbol for h in out] == ["A", "C"]          # B dropped, sorted by spike


# ---------------- the turnover conversion (brief's warning) ----------------

def _days(vols, turn_lacs, close):
    """Build a fake bhavcopy 'days' dict: 6 sessions, symbol 'X'."""
    from datetime import date, timedelta
    base = date(2026, 6, 1)
    dts = [base + timedelta(days=i) for i in range(6)]
    days = {d: {"X": (vols[i], turn_lacs, close)} for i, d in enumerate(dts)}
    return days, dts, dts[-1]


def test_turnover_converted_lacs_to_rs():
    # 2000 lacs == Rs 20 crore exactly -> should clear the floor
    days, dts, yday = _days([100, 100, 100, 100, 100, 150], turn_lacs=2000, close=50.0)
    row = build_eod_row("X", days, dts, yday, window=5)
    assert row.turnover_yday == 2000 * LACS_TO_RS == RS_20_CRORE
    assert eod_pass(row) is not None
    # 1999 lacs -> just under 20 cr -> filtered by value floor
    days2, dts2, yday2 = _days([100, 100, 100, 100, 100, 150], turn_lacs=1999, close=50.0)
    assert eod_pass(build_eod_row("X", days2, dts2, yday2, window=5)) is None


def test_build_row_volumes_oldest_first_yday_last():
    days, dts, yday = _days([10, 20, 30, 40, 50, 60], turn_lacs=3000, close=99.0)
    row = build_eod_row("X", days, dts, yday, window=5)
    assert row.volumes_5d == [20, 30, 40, 50, 60]   # last 5, oldest first
    assert row.volumes_5d[-1] == 60                 # yesterday last
    assert row.close_yday == 99.0


# ---------------- store round-trip ----------------

def test_store_shortlist_roundtrip():
    conn = db.connect(":memory:"); store.init_n500(conn)
    hits = [eod_pass(EodRow("A", [100]*4+[200], BIG_TURNOVER, 10.0)),
            eod_pass(EodRow("B", [100]*4+[150], BIG_TURNOVER, 20.0))]
    store.save_shortlist("2026-07-03", hits, conn)
    got = store.get_shortlist("2026-07-03", conn)
    assert len(got) == 2
    assert got[0]["symbol"] == "A" and got[0]["spike_ratio"] > got[1]["spike_ratio"]
    # re-run replaces, not duplicates
    store.save_shortlist("2026-07-03", hits[:1], conn)
    assert len(store.get_shortlist("2026-07-03", conn)) == 1


def _run_all() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t(); print(f"PASS {t.__name__}")
        except AssertionError as e:
            failed += 1; print(f"FAIL {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1; print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    raise SystemExit(_run_all())
