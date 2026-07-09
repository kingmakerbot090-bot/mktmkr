"""
test_fo_signals.py — F&O Phase-2 pure signals (FO_OI_MVP).

Synthetic UnderlyingDay rows; no store, no network. Run:
    pytest test_fo_signals.py
    python test_fo_signals.py
"""

from __future__ import annotations

from data.fo import fo_signals as fs


def _day(td, total, near, nxt, far, near_exp, close, n=3):
    """A fo_underlying_daily-shaped row dict."""
    return {"underlying": "TEST", "trade_date": td, "total_oi": total,
            "near_oi": near, "next_oi": nxt, "far_oi": far,
            "near_expiry": near_exp, "n_contracts": n,
            "close_near": close, "volume_total": 1000.0}


def test_regime_long_and_short_buildup():
    # day2: OI up >1% AND price up  -> LONG_BUILDUP
    days = [
        _day("2026-01-05", 1_000_000, 700_000, 200_000, 100_000, "2026-01-27", 100.0),
        _day("2026-01-06", 1_050_000, 750_000, 200_000, 100_000, "2026-01-27", 102.0),  # +5% OI, +2% px
        _day("2026-01-07", 1_100_000, 800_000, 200_000, 100_000, "2026-01-27", 99.0),   # +OI, -px
    ]
    regs = fs.regime_series(days)
    assert regs[0]["regime"] is None                 # first day, no prior
    assert regs[1]["regime"] == "LONG_BUILDUP"
    assert regs[2]["regime"] == "SHORT_BUILDUP"       # OI up, price down


def test_regime_neutral_on_small_moves():
    days = [
        _day("2026-01-05", 1_000_000, 700_000, 200_000, 100_000, "2026-01-27", 100.0),
        _day("2026-01-06", 1_001_000, 701_000, 200_000, 100_000, "2026-01-27", 100.05),  # tiny moves
    ]
    regs = fs.regime_series(days)
    assert regs[1]["regime"] == "NEUTRAL"


def test_regime_expiry_skip_in_window():
    # near expiry within buffer -> EXPIRY_SKIP regardless of the move
    days = [
        _day("2026-01-26", 1_000_000, 700_000, 200_000, 100_000, "2026-01-27", 100.0),
        _day("2026-01-27", 1_200_000, 900_000, 200_000, 100_000, "2026-01-27", 110.0),  # expiry day
    ]
    regs = fs.regime_series(days, expiry_buffer_days=3)
    assert regs[1]["regime"] == "EXPIRY_SKIP"


def test_streak_skips_expiry_not_a_break():
    # EXPIRY_SKIP in the middle is transparent; NEUTRAL breaks
    regs = [None, "LONG_BUILDUP", "LONG_BUILDUP", "EXPIRY_SKIP", "LONG_BUILDUP"]
    assert fs.current_streak(regs) == ("LONG_BUILDUP", 3)
    regs2 = ["LONG_BUILDUP", "LONG_BUILDUP", "NEUTRAL", "LONG_BUILDUP"]
    assert fs.current_streak(regs2) == ("LONG_BUILDUP", 1)   # NEUTRAL broke it
    assert fs.current_streak(["EXPIRY_SKIP", None]) == (None, 0)


def test_oi_percentile_rank_and_min_obs():
    # rising series: today is the max -> high percentile
    series = list(range(1, 41))            # 40 obs, today = 40 (the max)
    p = fs.oi_percentile(series, window=60, min_obs=20)
    assert p is not None and p > 0.95
    # today is the min -> low percentile
    series_low = list(range(40, 0, -1))    # today = 1 (the min)
    assert fs.oi_percentile(series_low) < 0.05
    # not enough history -> None
    assert fs.oi_percentile([1, 2, 3], min_obs=20) is None


def test_oi_percentile_windowing():
    # a spike today vs a flat trailing window -> near 1.0
    series = [100.0] * 59 + [500.0]
    assert fs.oi_percentile(series, window=60, min_obs=20) > 0.99


def test_delivery_fusion_long_short_and_none():
    assert fs.delivery_fusion("LONG_BUILDUP", 1.5) == "delivery-confirmed long buildup"
    assert fs.delivery_fusion("SHORT_BUILDUP", 2.0) == "delivery-confirmed short buildup"
    # below threshold -> no confirmation
    assert fs.delivery_fusion("LONG_BUILDUP", 0.5) is None
    # no cash data -> None
    assert fs.delivery_fusion("LONG_BUILDUP", None) is None
    # covering/unwinding are not "buildup" -> None even with high delivery
    assert fs.delivery_fusion("SHORT_COVERING", 3.0) is None
    assert fs.delivery_fusion(None, 3.0) is None


def test_put_call_ratio():
    rows = [
        {"option_type": "CE", "oi": 100, "strike": 500},
        {"option_type": "CE", "oi": 300, "strike": 520},
        {"option_type": "PE", "oi": 200, "strike": 480},
        {"option_type": "PE", "oi": 400, "strike": 500},
    ]
    assert fs.put_call_ratio(rows) == 600 / 400        # ΣPE/ΣCE = 1.5
    assert fs.put_call_ratio([{"option_type": "PE", "oi": 5, "strike": 1}]) is None  # no calls


def test_top_oi_strikes():
    rows = [
        {"option_type": "CE", "oi": 10, "strike": 500},
        {"option_type": "CE", "oi": 90, "strike": 520},
        {"option_type": "CE", "oi": 50, "strike": 540},
        {"option_type": "PE", "oi": 70, "strike": 480},
        {"option_type": "PE", "oi": 30, "strike": 460},
    ]
    s = fs.top_oi_strikes(rows, top=2)
    assert s["calls"] == [(520, 90), (540, 50)]        # highest-OI calls first
    assert s["puts"] == [(480, 70), (460, 30)]


def test_participant_parser_and_net():
    from data.fo import participant_oi as po
    csv = (
        '""Participant wise Open Interest as on Jul 07, 2026"",,,,,,,,,,,,,,\n'
        "Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short,"
        "Option Index Call Long,Option Index Put Long,Option Index Call Short,Option Index Put Short,"
        "Option Stock Call Long,Option Stock Put Long,Option Stock Call Short,Option Stock Put Short,"
        "Total Long Contracts,Total Short Contracts\n"
        "Client,228252,64093,3162432,246922,1803242,1500941,1631914,2015837,1779543,675542,1083796,940303,9149952,5982864\n"
        "FII,32710,271548,3845780,3242088,355937,718833,544458,275050,164789,235205,259677,162062,5353254,4754883\n"
        "TOTAL,380583,380583,8163241,8163241,2748007,2878143,2748007,2878143,2854300,1868354,2854300,1868354,18892629,18892629\n"
    )
    rows = po.parse_participant_csv(csv)
    assert {r["client_type"] for r in rows} == {"Client", "FII", "TOTAL"}   # header/title dropped
    fii = next(r for r in rows if r["client_type"] == "FII")
    assert fii["fut_idx_long"] == 32710 and fii["fut_idx_short"] == 271548
    net = po.participant_net(fii)
    assert net["index_fut_net"] == 32710 - 271548      # net SHORT index futures
    assert net["stock_fut_net"] == 3845780 - 3242088   # net LONG stock futures
    assert net["total_net"] == 5353254 - 4754883


def test_backtest_streak_series_and_forward_return():
    from data.fo import backtest as bt
    # streak ending at each day; EXPIRY_SKIP bridges, NEUTRAL breaks
    regs = [None, "LONG_BUILDUP", "LONG_BUILDUP", "EXPIRY_SKIP", "LONG_BUILDUP", "NEUTRAL"]
    assert bt.streak_series(regs) == [0, 1, 2, 2, 3, 1]      # index4 == 3 bridges the skip
    closes = [100.0, 110.0, 121.0]
    assert abs(bt.forward_return(closes, 0, 1) - 0.10) < 1e-9
    assert abs(bt.forward_return(closes, 0, 2) - 0.21) < 1e-9
    assert bt.forward_return(closes, 1, 2) is None            # out of range
    assert bt.forward_return([0.0, 100.0], 0, 1) is None      # bad base price
    assert bt._signed("LONG_BUILDUP", 0.02) == 0.02           # bullish keeps sign
    assert bt._signed("SHORT_BUILDUP", 0.02) == -0.02         # bearish flips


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
    print(f"\n{len(tests)-failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    raise SystemExit(_run_all())
