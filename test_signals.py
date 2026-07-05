"""
test_signals.py — unit tests for the three EOD signals (synthetic data).

Pure functions, so the tests are exact: small frames with hand-computed
expectations. Runnable two ways:
    pytest test_signals.py
    python test_signals.py        # no pytest needed
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

import signals


def _frame(volume=None, delivery=None, close=None) -> pd.DataFrame:
    """Build a candle frame from whichever columns a test supplies."""
    data = {}
    n = max(len(x) for x in (volume, delivery, close) if x is not None)
    if volume is not None:
        data["volume"] = volume
    if delivery is not None:
        data["delivery_pct"] = delivery
    if close is not None:
        data["close"] = close
    else:
        data.setdefault("close", [100.0] * n)
    return pd.DataFrame(data)


def test_volume_z_exact():
    # volumes 10,20,30,40 ; window=3. At idx3 the trailing window is [10,20,30]:
    # mean=20, popstd=sqrt(200/3)=8.16497, z=(40-20)/8.16497=2.4495.
    df = _frame(volume=[10, 20, 30, 40])
    z = signals.volume_z(df, window=3)
    assert math.isclose(z.iloc[3], 2.449489, abs_tol=1e-4), z.iloc[3]
    # first `window` rows lack a full trailing baseline -> NaN
    assert z.iloc[:3].isna().all()


def test_volume_z_flat_is_nan_not_inf():
    # constant volume -> zero-variance baseline -> NaN (never +/-inf)
    df = _frame(volume=[100, 100, 100, 100, 100])
    z = signals.volume_z(df, window=3)
    assert not np.isinf(z.to_numpy()).any()
    assert z.iloc[4] != z.iloc[4] or pd.isna(z.iloc[4])  # NaN


def test_delivery_jump_rising():
    # delivery climbing hard at the end -> positive jump
    df = _frame(delivery=[30, 31, 29, 30, 60])
    j = signals.delivery_jump(df, window=3)
    assert j.iloc[4] > 3, j.iloc[4]


def test_pv_divergence_flat_price_high_vol_fires():
    # last bar: ~5x volume, price dead flat over the window -> strong signal.
    # baseline volume must vary (a constant baseline => zero-var => NaN z, which
    # is covered separately by test_volume_z_flat_is_nan_not_inf).
    df = _frame(
        volume=[90, 100, 110, 95, 105, 100, 98, 500],
        close=[100] * 8,
    )
    pv = signals.pv_divergence(df, window=3, flat_band=0.05)
    assert pv.iloc[7] > 0, pv.iloc[7]
    # with flat price (return 0) the damping factor is 1, so pv == volume_z
    vz = signals.volume_z(df, window=3).clip(lower=0)
    assert math.isclose(pv.iloc[7], vz.iloc[7], rel_tol=1e-9)


def test_pv_divergence_price_ran_is_damped_to_zero():
    # same volume spike but price ran +30% over the window -> visible breakout,
    # not stealth accumulation -> damped to 0
    df = _frame(
        volume=[90, 100, 110, 95, 105, 100, 98, 500],
        close=[100, 100, 100, 100, 110, 120, 130, 140],
    )
    pv = signals.pv_divergence(df, window=3, flat_band=0.05)
    assert pv.iloc[7] == 0.0, pv.iloc[7]


def test_pv_divergence_low_volume_no_signal():
    # volume not elevated (declining) -> volume_z<=0 -> pv clipped to 0
    df = _frame(
        volume=[500, 400, 300, 200, 100],
        close=[100] * 5,
    )
    pv = signals.pv_divergence(df, window=3, flat_band=0.05)
    assert pv.iloc[4] == 0.0, pv.iloc[4]


def test_functions_are_pure_no_mutation():
    df = _frame(volume=[10, 20, 30, 40], delivery=[30, 40, 50, 60], close=[100, 101, 102, 103])
    snapshot = df.copy(deep=True)
    signals.volume_z(df, window=2)
    signals.delivery_jump(df, window=2)
    signals.pv_divergence(df, window=2)
    signals.compute_all(df, window=2)
    pd.testing.assert_frame_equal(df, snapshot)


def test_compute_all_columns_and_alignment():
    df = _frame(volume=[10, 20, 30, 40], delivery=[30, 40, 50, 60], close=[100, 101, 102, 103])
    out = signals.compute_all(df, window=2)
    assert list(out.columns) == ["volume_z", "delivery_jump", "pv_divergence"]
    assert out.index.equals(df.index)


def test_compute_all_missing_delivery_column_is_nan_not_error():
    df = _frame(volume=[10, 20, 30, 40])  # no delivery_pct
    out = signals.compute_all(df, window=2)
    assert out["delivery_jump"].isna().all()
    assert out["volume_z"].notna().any()  # volume signal still works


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
