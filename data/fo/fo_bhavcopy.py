"""
data/fo/fo_bhavcopy.py — NSE F&O bhavcopy ingestion (futures + options).

Mirrors the equity bhavcopy.py cookie/session pattern. Pulls the daily NSE F&O
UDiFF bhavcopy (one zip/day covering every contract), parses:
  - futures (FinInstrmTp STF=stock, IDF=index) -> fo_aggregate.ContractRow, then
    fo_aggregate.aggregate_day per underlying -> fo_underlying_daily
  - options (STO/IDO) -> fo_options raw (for Phase-3 PCR; not processed yet)

Rollover rule (CLAUDE.md / FO_OI_MVP): regime labels NEVER come from raw
near-month OI change — only from fo_aggregate's total-OI delta downstream. So we
store per-contract OI faithfully and let fo_aggregate collapse it; we do not
persist the bhavcopy's per-contract ChngInOpnIntrst (rollover-distorted).

Entry points:
    fetch_fo_bhavcopy(d, session=None) -> pd.DataFrame   # raw UDiFF frame
    ingest_day(d, conn, ...) -> dict                      # parse+store+aggregate
    backfill(days=200, ...) -> dict                       # resumable, rate-limited

CLI:
    python -m data.fo.fo_bhavcopy               # ingest latest available day + spot-check
    python -m data.fo.fo_bhavcopy --backfill 200
"""

from __future__ import annotations

import argparse
import io
import time
import zipfile
from datetime import date, timedelta

import pandas as pd
import requests

import bhavcopy
import db
from data.fo import store
from fo_aggregate import ContractRow, aggregate_day

# NSE F&O UDiFF common bhavcopy (post-2024 format), one zip per trading day.
_FO_URL = ("https://nsearchives.nseindia.com/content/fo/"
           "BhavCopy_NSE_FO_0_0_0_{yyyymmdd}_F_0000.csv.zip")

_FUT_TYPES = ("STF", "IDF")   # stock future, index future
_OPT_TYPES = ("STO", "IDO")   # stock option, index option


def fetch_fo_bhavcopy(d: date, session: requests.Session | None = None) -> pd.DataFrame:
    """Fetch + unzip the F&O bhavcopy for a date. Raises HTTPError on holiday/weekend 404."""
    url = _FO_URL.format(yyyymmdd=d.strftime("%Y%m%d"))
    sess = session or bhavcopy._new_session()
    resp = sess.get(url, timeout=30)
    resp.raise_for_status()
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    df = pd.read_csv(io.BytesIO(zf.read(zf.namelist()[0])))
    df.columns = [c.strip() for c in df.columns]
    return df


def _prep(df: pd.DataFrame) -> pd.DataFrame:
    """Coerce the columns we use; parse expiry to date."""
    df = df.copy()
    df["FinInstrmTp"] = df["FinInstrmTp"].astype(str).str.strip()
    df["TckrSymb"] = df["TckrSymb"].astype(str).str.strip()
    df["expiry_d"] = pd.to_datetime(df["XpryDt"], errors="coerce").dt.date
    for col in ("OpnIntrst", "TtlTradgVol", "ClsPric", "StrkPric"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    if "OptnTp" in df.columns:
        df["OptnTp"] = df["OptnTp"].astype(str).str.strip()
    return df


def ingest_day(
    d: date,
    conn,
    *,
    session: requests.Session | None = None,
    store_options: bool = True,
) -> dict:
    """Fetch one day, store contracts (+options), aggregate per underlying, store dailies.

    Uses the passed connection WITHOUT committing (caller/backfill commits) so a
    day is one atomic unit.
    """
    df = _prep(fetch_fo_bhavcopy(d, session))
    td = d.isoformat()

    # --- futures -> storage rows + ContractRows grouped by underlying ---
    fut = df[df["FinInstrmTp"].isin(_FUT_TYPES)]
    contract_rows: list[tuple] = []
    by_ul: dict[str, list[ContractRow]] = {}
    for r in fut.itertuples(index=False):
        exp = r.expiry_d
        if exp is None or pd.isna(r.OpnIntrst):
            continue
        oi = float(r.OpnIntrst)
        vol = float(r.TtlTradgVol) if not pd.isna(r.TtlTradgVol) else 0.0
        close = float(r.ClsPric) if not pd.isna(r.ClsPric) else 0.0
        by_ul.setdefault(r.TckrSymb, []).append(
            ContractRow(underlying=r.TckrSymb, expiry=exp, oi=oi, volume=vol, close=close))
        contract_rows.append((td, r.TckrSymb, exp.isoformat(), r.FinInstrmTp, oi, vol, close))

    # --- options -> raw storage rows (Phase-3 PCR; not processed here) ---
    option_rows: list[tuple] = []
    if store_options:
        opt = df[df["FinInstrmTp"].isin(_OPT_TYPES)]
        for r in opt.itertuples(index=False):
            exp = r.expiry_d
            if exp is None or pd.isna(r.StrkPric) or r.OptnTp not in ("CE", "PE"):
                continue
            oi = float(r.OpnIntrst) if not pd.isna(r.OpnIntrst) else 0.0
            vol = float(r.TtlTradgVol) if not pd.isna(r.TtlTradgVol) else 0.0
            option_rows.append((td, r.TckrSymb, exp.isoformat(), float(r.StrkPric),
                                r.OptnTp, oi, vol))

    # --- aggregate to underlying via the rollover-robust keystone ---
    dailies = []
    for ul, crs in by_ul.items():
        ud = aggregate_day(ul, d, crs)
        if ud is not None:
            dailies.append(ud.to_dict())

    store.save_contracts(contract_rows, conn)
    store.save_options(option_rows, conn)
    store.save_underlying_days(dailies, conn)
    return {"date": td, "contracts": len(contract_rows),
            "options": len(option_rows), "underlyings": len(dailies)}


def backfill(
    *,
    days: int = 200,
    pause: float = 0.6,
    store_options: bool = True,
    conn=None,
    verbose: bool = True,
) -> dict:
    """Ingest the last ``days`` calendar days, oldest-first-safe and resumable.

    Skips weekends, skips days already in fo_underlying_daily (resume), treats a
    404 as a holiday and moves on. Commits per day so an interrupted run keeps
    everything ingested so far. ~200 calendar days ≈ 6 months of trading.
    """
    owns = conn is None
    c = conn or db.connect()
    sess = bhavcopy._new_session()
    store.init_fo(c)

    end = bhavcopy.latest_trading_day()
    start = end - timedelta(days=days)
    done = skipped = holidays = failed = 0
    d = end
    try:
        while d >= start:
            if d.weekday() >= 5:            # weekend
                d -= timedelta(days=1)
                continue
            td = d.isoformat()
            if store.has_day(td, c):
                skipped += 1
                d -= timedelta(days=1)
                continue
            try:
                s = ingest_day(d, c, session=sess, store_options=store_options)
                c.commit()
                done += 1
                if verbose:
                    print(f"[fo] {td}  contracts={s['contracts']:>4} "
                          f"options={s['options']:>6} underlyings={s['underlyings']:>4}")
            except requests.HTTPError:
                holidays += 1                # weekend/holiday — no file
            except Exception as exc:         # noqa: BLE001 — surface, keep going
                failed += 1
                print(f"[fo] {td}  ERROR {type(exc).__name__}: {exc}")
            time.sleep(pause)                # rate-limit — be polite to NSE
            d -= timedelta(days=1)
    finally:
        if owns:
            c.close()

    summary = {"ingested": done, "already_had": skipped,
               "holidays_skipped": holidays, "failed": failed,
               "from": start.isoformat(), "to": end.isoformat()}
    if verbose:
        print(f"[fo] backfill done: {summary}")
    return summary


def _spot_check(conn, n: int = 3) -> None:
    """Print total-OI for a few well-known underlyings on the latest day, to eyeball
    against any public OI dashboard (deliverable of Phase 1)."""
    cov = store.coverage(conn)
    print(f"\ncoverage: {cov}")
    latest = cov.get("mx")
    if not latest:
        return
    print(f"\nspot-check (latest={latest}) — total OI across live expiries:")
    for ul in ("RELIANCE", "HDFCBANK", "TATASTEEL", "SBIN", "NIFTY")[:max(n, 5)]:
        rows = store.get_underlying_series(ul, conn)
        row = next((r for r in reversed(rows) if r["trade_date"] == latest), None)
        if row:
            print(f"  {ul:<12} total_oi={row['total_oi']:>15,.0f}  "
                  f"near={row['near_oi']:>14,.0f}  next={row['next_oi']:>13,.0f}  "
                  f"n_expiries={row['n_contracts']}  near_exp={row['near_expiry']}")


def main() -> None:
    p = argparse.ArgumentParser(description="NSE F&O bhavcopy ingestion (Phase 1).")
    p.add_argument("--backfill", type=int, metavar="DAYS",
                   help="ingest the last N calendar days (resumable); ~200 ≈ 6 months")
    p.add_argument("--pause", type=float, default=0.6, help="seconds between fetches")
    p.add_argument("--no-options", action="store_true", help="skip storing option rows")
    args = p.parse_args()

    conn = db.connect()
    store.init_fo(conn)
    try:
        if args.backfill:
            backfill(days=args.backfill, pause=args.pause,
                     store_options=not args.no_options, conn=conn)
        else:
            d = bhavcopy.latest_trading_day()
            for _ in range(6):               # step back over holidays to latest available
                try:
                    s = ingest_day(d, conn, store_options=not args.no_options)
                    conn.commit()
                    print(f"[fo] ingested {s}")
                    break
                except requests.HTTPError:
                    d -= timedelta(days=1)
                    while d.weekday() >= 5:
                        d -= timedelta(days=1)
            else:
                print("[fo] no F&O bhavcopy found in the last 6 days")
        _spot_check(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
