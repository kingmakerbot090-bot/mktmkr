"""
dashboard.py — local web view of the accumulation screen + LIVE depth (stdlib).

Two tabs at http://127.0.0.1:8000 :
  - Screen   : the ranked EOD mid/small-cap watchlist (category-tagged: delivery-
               confirmed accumulation vs rebalance/churn false positives).
  - Live     : real-time depth — alerts feed + per-name OBI / bidder_div and the
               temporal flags (stack_then_pull, order_flicker). Auto-polls the
               ticks/alerts tables that ticker.py writes during market hours.

Reads live from scanner.db (+ watchlist.csv), so it reflects re-ranks and the
running ticker. Bound to localhost only. A screen, never advice.

Run:
    python dashboard.py            # http://127.0.0.1:8000
    python dashboard.py --port 8050
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pandas as pd

import db
import rank

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

WATCHLIST_CSV = Path(__file__).parent / "watchlist.csv"
STATIC_DIR = Path(__file__).parent / "static"
RECENT_TICK_WINDOW_S = 300  # live view shows only ticks within 5 min of the newest

# --- charts (CHARTS_MVP): read-only series for Lightweight Charts. Daily series
# use 'yyyy-mm-dd' business-day strings (the one time convention for EOD bars). ---
CHART_DEFAULT_DAYS = 250
CHART_MAX_BARS = 1000
VOL_SPIKE_Z = 2.0  # UNTUNED: volume_z above which a bar gets a VOL_SPIKE marker


def _num(v):
    if v is None:
        return None
    try:
        return round(float(v), 3)
    except (TypeError, ValueError):
        return None


def categorize(volume_z, delivery_jump) -> str:
    """Tag a row by accumulation profile (see the rebalance-day finding)."""
    vz = volume_z if volume_z is not None else 0.0
    dj = delivery_jump if delivery_jump is not None else 0.0
    if vz > 3 and dj < 0:
        return "churn"          # big volume, delivery FALLING -> rebalance/churn
    if vz > 0 and dj > 0:
        return "accumulation"   # volume up AND delivery rising -> the real screen
    return "other"


def load_rows() -> tuple[list[dict], dict]:
    """Load the ranked watchlist (csv if present, else compute), tagged."""
    if WATCHLIST_CSV.exists():
        df = pd.read_csv(WATCHLIST_CSV)
    else:
        conn = db.connect()
        df = rank.rank_universe(conn, write=False)
        conn.close()

    if df.empty:
        return [], {"date": None, "n": 0, "accumulation": 0, "churn": 0, "other": 0}

    df = df.where(pd.notna(df), None)
    rows: list[dict] = []
    for _, r in df.iterrows():
        cat = categorize(r.get("volume_z"), r.get("delivery_jump"))
        rows.append({
            "rank": int(r["rank"]) if r.get("rank") is not None else None,
            "symbol": r["symbol"],
            "volume_z": _num(r.get("volume_z")),
            "delivery_jump": _num(r.get("delivery_jump")),
            "pv_divergence": _num(r.get("pv_divergence")),
            "composite": _num(r.get("composite")),
            "category": cat,
        })

    meta = {
        "date": str(df["date"].iloc[0]) if "date" in df.columns else None,
        "n": len(rows),
        "accumulation": sum(1 for x in rows if x["category"] == "accumulation"),
        "churn": sum(1 for x in rows if x["category"] == "churn"),
        "other": sum(1 for x in rows if x["category"] == "other"),
    }
    return rows, meta


def load_candles(symbol: str, n: int = 60) -> list[dict]:
    """Last ``n`` candles for one symbol (for the expand-row sparklines)."""
    conn = db.connect()
    try:
        cdf = db.get_candles(symbol, conn).tail(n)
    finally:
        conn.close()
    cdf = cdf.where(pd.notna(cdf), None)
    return [
        {"date": row["date"], "close": _num(row.get("close")),
         "volume": _num(row.get("volume")), "delivery_pct": _num(row.get("delivery_pct"))}
        for _, row in cdf.iterrows()
    ]


def load_live(limit_alerts: int = 60) -> dict:
    """Latest depth state per streaming name + the recent alert feed.

    Reads what ticker.py has written this session. Empty until the ticker runs
    during market hours. Tolerates a fresh DB with no ticks table rows yet.
    """
    conn = db.connect()
    try:
        alerts = [dict(r) for r in conn.execute(
            "SELECT ts, symbol, composite, message, alert_type, severity, stack_tag "
            "FROM alerts ORDER BY id DESC LIMIT ?", (limit_alerts,)).fetchall()]
        # latest tick per symbol
        ticks = [dict(r) for r in conn.execute(
            "SELECT symbol, instrument_token, ts, last_price, obi, bidder_div, "
            "bidder_div_persistence, bid_orders_flicker, max_bid_withdrawal, "
            "temporal_flags FROM ticks "
            "WHERE id IN (SELECT MAX(id) FROM ticks GROUP BY symbol) "
            "ORDER BY symbol").fetchall()]
        total_ticks = conn.execute("SELECT COUNT(*) FROM ticks").fetchone()[0]
    finally:
        conn.close()

    # Drop stale ticks from earlier sessions: the latest-per-symbol query returns
    # the last tick EVER for each symbol, so names no longer streaming show their
    # frozen close-time book. Keep only ticks within RECENT_TICK_WINDOW_S of the
    # newest tick (relative compare — robust to the ts timezone format).
    if ticks:
        parsed = pd.to_datetime([t["ts"] for t in ticks], utc=True, errors="coerce")
        newest = parsed.max()
        if pd.notna(newest):
            ticks = [t for t, p in zip(ticks, parsed)
                     if pd.notna(p) and (newest - p).total_seconds() <= RECENT_TICK_WINDOW_S]

    for t in ticks:
        for k in ("last_price", "obi", "bidder_div", "bidder_div_persistence",
                  "bid_orders_flicker", "max_bid_withdrawal"):
            t[k] = _num(t.get(k))
    for a in alerts:
        a["composite"] = _num(a.get("composite"))

    return {"alerts": alerts, "ticks": ticks, "total_ticks": total_ticks}


_STATE_ORDER = {"FLAGGED": 0, "WATCHING": 1, "CANDIDATE": 2, "COOLING": 3, "EXPIRED": 4}


def load_brain() -> dict:
    """Every stock in the brain lifecycle + per-state counts. EOD and live
    evidence parsed but kept SEPARATE (never merged)."""
    conn = db.connect()
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM stock_state").fetchall()]
    finally:
        conn.close()
    for r in rows:
        r["eod"] = json.loads(r["eod_signature_json"]) if r.get("eod_signature_json") else None
        r["live"] = json.loads(r["live_evidence_json"]) if r.get("live_evidence_json") else None
        r["confidence"] = _num(r.get("confidence"))
        r["eod_score"] = _num(r.get("eod_score"))
    rows.sort(key=lambda r: (_STATE_ORDER.get(r["state"], 9), -(r["confidence"] or 0)))
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    return {"stocks": rows, "counts": counts}


def load_n500(refresh: bool = False) -> dict:
    """N500 momentum: latest live hits + the EOD shortlist behind them.

    refresh=True runs a fresh live momentum scan (needs a valid token + open
    market); otherwise returns the last stored hits. Separate from the
    manipulation Screen/Brain — this is the momentum/interest sibling scanner.
    """
    from n500 import store
    conn = db.connect()
    try:
        store.init_n500(conn)
        scan_date = store.latest_shortlist_date(conn)
        shortlist = store.get_shortlist(scan_date, conn) if scan_date else []
    finally:
        conn.close()

    scan_error = None
    if refresh:
        try:
            from n500.live_stage import run_live_stage
            run_live_stage()
        except Exception as exc:  # noqa: BLE001 — surface, don't crash the tab
            scan_error = str(exc)[:120]

    conn = db.connect()
    try:
        hits = store.latest_hits(conn)
    finally:
        conn.close()
    return {"scan_date": scan_date, "scan_ts": hits["scan_ts"],
            "hits": hits["rows"], "shortlist": shortlist,
            "n_shortlist": len(shortlist), "error": scan_error}


def load_structural() -> dict:
    """Operability-ranked structural pool (the front-gate view)."""
    from structural.operability import OPERABILITY_CUTOFF, rank_operability
    conn = db.connect()
    try:
        ranked = rank_operability(conn)
    finally:
        conn.close()
    keys = ("promoter_pct", "inst_pct", "public_pct", "n_holders",
            "float_tightness", "promoter_conc", "institution_absence", "alloty_flag")
    stocks = [{"symbol": s.symbol, "operability": s.operability,
               "holder_explosion": s.holder_explosion, "quarter": s.quarter,
               **{k: s.components.get(k) for k in keys}} for s in ranked]
    return {"cutoff": OPERABILITY_CUTOFF,
            "operable": sum(1 for s in stocks if s["operability"] >= OPERABILITY_CUTOFF),
            "stocks": stocks}


def load_structural_detail(symbol: str) -> dict:
    """Per-stock structural evidence: shareholding trend + events + deals."""
    from structural.operability import score_symbol
    conn = db.connect()
    try:
        sh = db.get_shareholding(symbol, conn)
        events = db.get_corp_events(symbol, conn)[:15]
        deals = db.get_deals(symbol, conn)[:15]
        o = score_symbol(symbol, conn)
    finally:
        conn.close()
    return {"symbol": symbol,
            "operability": o.operability if o else None,
            "holder_explosion": o.holder_explosion if o else None,
            "components": o.components if o else {},
            "shareholding": sh, "events": events, "deals": deals}


def load_transitions(symbol: str) -> list[dict]:
    conn = db.connect()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT from_state, to_state, reason, confidence, ts FROM state_transitions "
            "WHERE symbol = ? ORDER BY id DESC LIMIT 50", (symbol,)).fetchall()]
    finally:
        conn.close()
    for r in rows:
        r["confidence"] = _num(r.get("confidence"))
    return rows


def load_fo(refresh: bool = False) -> dict:
    """F&O positioning scan table + FII participant summary (sibling tool)."""
    from data.fo import participant_oi, store as fo_store
    conn = db.connect()
    try:
        fo_store.init_fo(conn)
        if refresh:
            from data.fo import scan as fo_scan
            fo_scan.run_scan(conn)
        rows = fo_store.get_scan_results(conn=conn)
        part = participant_oi.participant_summary(conn)
    finally:
        conn.close()
    return {"rows": rows, "participant": part,
            "trade_date": rows[0]["trade_date"] if rows else None}


def load_fo_detail(underlying: str) -> dict:
    """Per-underlying F&O detail: OI trend + regime history + PCR/max-OI strikes."""
    from data.fo import fo_signals, store as fo_store
    conn = db.connect()
    try:
        series = fo_store.get_underlying_series(underlying, conn)
        regs = fo_signals.regime_series(series)
        opt = fo_signals.options_signal(underlying, conn, scope="near")
    finally:
        conn.close()
    trend = [{"date": d["trade_date"], "total_oi": d["total_oi"],
              "close": d["close_near"]} for d in series]
    regime = [{"date": r["trade_date"], "regime": r["regime"]} for r in regs]
    return {"underlying": underlying, "trend": trend, "regime": regime,
            "pcr": opt["pcr"] if opt else None,
            "expiry": opt["expiry"] if opt else None,
            "max_call_strikes": opt["max_call_strikes"] if opt else [],
            "max_put_strikes": opt["max_put_strikes"] if opt else []}


def _clamp_days(days: int) -> int:
    try:
        return max(1, min(int(days), CHART_MAX_BARS))
    except (TypeError, ValueError):
        return CHART_DEFAULT_DAYS


def load_chart_candles(symbol: str, days: int) -> list[dict]:
    """OHLC bars for Lightweight Charts, ascending by business day."""
    days = _clamp_days(days)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT date, open, high, low, close FROM candles "
            "WHERE symbol=? AND open IS NOT NULL AND close IS NOT NULL "
            "ORDER BY date DESC LIMIT ?", (symbol, days)).fetchall()
    finally:
        conn.close()
    out = [{"time": r["date"], "open": r["open"], "high": r["high"],
            "low": r["low"], "close": r["close"]} for r in rows]
    out.reverse()
    return out


def load_chart_volume(symbol: str, days: int) -> list[dict]:
    days = _clamp_days(days)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT date, volume, open, close FROM candles "
            "WHERE symbol=? AND volume IS NOT NULL ORDER BY date DESC LIMIT ?",
            (symbol, days)).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        up = (r["close"] or 0) >= (r["open"] or 0)
        out.append({"time": r["date"], "value": r["volume"],
                    "color": "rgba(52,208,106,.45)" if up else "rgba(239,83,80,.45)"})
    out.reverse()
    return out


def load_chart_delivery(symbol: str, days: int) -> list[dict]:
    days = _clamp_days(days)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT date, delivery_pct FROM candles "
            "WHERE symbol=? AND delivery_pct IS NOT NULL ORDER BY date DESC LIMIT ?",
            (symbol, days)).fetchall()
    finally:
        conn.close()
    out = [{"time": r["date"], "value": r["delivery_pct"]} for r in rows]
    out.reverse()
    return out


def _ts_to_date(ts) -> str:
    """Map a stored timestamp (unix int/float OR ISO string) to 'yyyy-mm-dd'."""
    if ts is None:
        return ""
    if isinstance(ts, (int, float)):
        from datetime import datetime
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    return str(ts)[:10]


def load_chart_markers(symbol: str, days: int) -> list[dict]:
    """Our stored evidence stamped on the exact bars: VOL_SPIKE (scores),
    STATE_TRANSITION (state_transitions), BID_STACK (alerts), CATALYST_NOTE
    (corp_events). Only markers whose date matches a shown bar are returned, so
    they always align to the candle time scale."""
    days = _clamp_days(days)
    conn = db.connect()
    markers: list[dict] = []
    try:
        cd = conn.execute(
            "SELECT date FROM candles WHERE symbol=? AND close IS NOT NULL "
            "ORDER BY date DESC LIMIT ?", (symbol, days)).fetchall()
        if not cd:
            return []
        dates = {r["date"] for r in cd}
        since = min(dates)

        for r in conn.execute(
                "SELECT date, volume_z FROM scores WHERE symbol=? AND date>=? AND volume_z>=?",
                (symbol, since, VOL_SPIKE_Z)).fetchall():
            if r["date"] in dates:
                markers.append({"time": r["date"], "type": "VOL_SPIKE",
                                "text": f"volume_z {r['volume_z']:.1f}", "severity": round(r["volume_z"], 2)})

        for r in conn.execute(
                "SELECT ts, from_state, to_state, reason, confidence FROM state_transitions "
                "WHERE symbol=? ORDER BY id", (symbol,)).fetchall():
            d = _ts_to_date(r["ts"])
            if d in dates:
                markers.append({"time": d, "type": "STATE_TRANSITION", "to_state": r["to_state"],
                                "text": f"{r['from_state']}→{r['to_state']}: {r['reason']}",
                                "severity": r["confidence"]})

        for r in conn.execute(
                "SELECT ts, message, severity, stack_tag FROM alerts "
                "WHERE symbol=? AND alert_type LIKE 'bid_stack%'", (symbol,)).fetchall():
            d = _ts_to_date(r["ts"])
            if d in dates:
                tag = f" [{r['stack_tag']}]" if r["stack_tag"] else ""
                markers.append({"time": d, "type": "BID_STACK",
                                "text": (r["message"] or "bid stacking") + tag, "severity": r["severity"]})

        try:
            for r in conn.execute(
                    "SELECT event_date, category, headline FROM corp_events "
                    "WHERE symbol=? AND category!='OTHER' AND event_date>=?",
                    (symbol, since)).fetchall():
                if r["event_date"] in dates:
                    markers.append({"time": r["event_date"], "type": "CATALYST_NOTE",
                                    "text": f"{r['category']}: {r['headline']}", "severity": None})
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()
    markers.sort(key=lambda m: m["time"])
    return markers


_CHART_LOADERS = {"candles": load_chart_candles, "volume": load_chart_volume,
                  "delivery": load_chart_delivery, "markers": load_chart_markers}


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Accumulation Screen + Live Depth</title>
<style>
  /* --- validated palette (dark): plane/panels, reserved status, ink ramp --- */
  :root{
    color-scheme:dark;
    --plane:#0b0b0a; --panel:#161615; --panel-2:#1c1c1a; --tile:#201f1d;
    --line:rgba(255,255,255,.07); --line-2:rgba(255,255,255,.12);
    --ink:#f1f0ea; --ink-2:#b6b5aa; --ink-3:#84837c;
    --accent:#3987e5; --accent-dim:rgba(57,135,229,.16);
    --good:#34d06a; --good-bg:rgba(12,163,12,.15);
    --warn:#f0b429; --warn-bg:rgba(250,178,25,.13);
    --serious:#ec835a; --serious-bg:rgba(236,131,90,.13);
    --crit:#ef5350; --crit-bg:rgba(208,59,59,.15);
  }
  *{box-sizing:border-box;}
  body{margin:0;background:var(--plane);color:var(--ink-2);
    font:13px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
    -webkit-font-smoothing:antialiased;}
  ::-webkit-scrollbar{width:10px;height:10px;}
  ::-webkit-scrollbar-thumb{background:#2c2c29;border-radius:6px;}
  ::-webkit-scrollbar-track{background:transparent;}
  /* app bar */
  .appbar{display:flex;align-items:center;gap:18px;padding:11px 20px;
    background:linear-gradient(180deg,#141413,#0f0f0e);border-bottom:1px solid var(--line);}
  .brand{display:flex;align-items:center;gap:11px;}
  .brand .mark{width:28px;height:28px;border-radius:8px;display:grid;place-items:center;
    background:linear-gradient(135deg,var(--accent),#134a8f);color:#fff;font-weight:700;
    font-size:14px;letter-spacing:-.5px;box-shadow:0 1px 3px rgba(0,0,0,.4);}
  .brand h1{margin:0;font-size:13.5px;font-weight:650;color:var(--ink);letter-spacing:.2px;}
  .brand .tag{font-size:11px;color:var(--ink-3);margin-top:1px;}
  .kpis{margin-left:auto;display:flex;gap:8px;flex-wrap:wrap;}
  .kpi{background:var(--tile);border:1px solid var(--line);border-radius:8px;padding:5px 13px;
    min-width:74px;text-align:right;}
  .kpi .v{font-size:16px;font-weight:650;color:var(--ink);line-height:1.15;
    font-variant-numeric:tabular-nums;}
  .kpi .l{font-size:9.5px;text-transform:uppercase;letter-spacing:.07em;color:var(--ink-3);margin-top:1px;}
  .kpi.good .v{color:var(--good);} .kpi.warn .v{color:var(--warn);} .kpi.crit .v{color:var(--crit);}
  /* tabs */
  .tabs{display:flex;gap:2px;padding:0 12px;background:var(--panel);
    border-bottom:1px solid var(--line);position:sticky;top:0;z-index:6;overflow-x:auto;}
  .tab{padding:11px 15px;color:var(--ink-3);cursor:pointer;font-size:12.5px;font-weight:550;
    border-bottom:2px solid transparent;user-select:none;white-space:nowrap;}
  .tab:hover{color:var(--ink-2);}
  .tab.on{color:var(--ink);border-bottom-color:var(--accent);}
  /* type helpers */
  .sub{color:var(--ink-3);font-size:12px;}
  .warn{color:var(--warn);}
  .foot{padding:14px 20px;color:var(--ink-3);font-size:11.5px;}
  h1{margin:0;}
  /* filter bar + controls */
  .bar{padding:10px 20px;display:flex;gap:8px;flex-wrap:wrap;align-items:center;
    border-bottom:1px solid var(--line);background:var(--plane);position:sticky;top:42px;z-index:5;}
  button.f{background:var(--panel-2);color:var(--ink-2);border:1px solid var(--line-2);
    padding:6px 12px;border-radius:7px;cursor:pointer;font-size:12px;font-weight:550;transition:.12s;}
  button.f:hover{border-color:var(--ink-3);color:var(--ink);}
  button.f.on{background:var(--accent-dim);border-color:var(--accent);color:#7ab4f2;}
  button.f:disabled{opacity:.5;cursor:default;}
  input{background:var(--panel-2);color:var(--ink);border:1px solid var(--line-2);
    padding:6px 11px;border-radius:7px;min-width:170px;font-size:12px;}
  input:focus{outline:none;border-color:var(--accent);}
  input::placeholder{color:var(--ink-3);}
  /* pills / badges */
  .pill{padding:2px 8px;border-radius:6px;font-size:11px;font-weight:600;white-space:nowrap;letter-spacing:.02em;}
  .accumulation{background:var(--good-bg);color:var(--good);}
  .churn{background:var(--crit-bg);color:var(--crit);}
  .other{background:rgba(255,255,255,.06);color:var(--ink-3);}
  .flag{background:var(--warn-bg);color:var(--warn);margin-left:4px;}
  /* tables */
  table{border-collapse:collapse;width:100%;}
  th,td{padding:8px 14px;text-align:right;border-bottom:1px solid var(--line);
    font-variant-numeric:tabular-nums;white-space:nowrap;}
  th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left;}
  thead th{background:var(--panel);color:var(--ink-3);
    font-size:10.5px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;
    cursor:pointer;user-select:none;border-bottom:1px solid var(--line-2);padding:9px 14px;}
  thead th:hover{color:var(--ink);}
  tbody td{color:var(--ink-2);}
  td b,tbody td b{color:var(--ink);font-weight:600;}
  tr.row:hover{background:rgba(255,255,255,.03);cursor:pointer;}
  .detail td,.trow td{background:#121211;font-size:12px;}
  .pos{color:var(--good);} .neg{color:var(--crit);} .mut{color:var(--ink-3);}
  /* status state badges */
  .st{padding:2px 9px;border-radius:6px;font-size:11px;font-weight:600;letter-spacing:.03em;}
  .st-FLAGGED{background:var(--warn-bg);color:var(--warn);}
  .st-WATCHING{background:var(--accent-dim);color:#7ab4f2;}
  .st-CANDIDATE{background:rgba(255,255,255,.06);color:var(--ink-3);}
  .st-COOLING{background:var(--serious-bg);color:var(--serious);}
  .st-EXPIRED{background:rgba(255,255,255,.04);color:var(--ink-3);}
  /* confidence meter */
  .cbar{height:6px;background:rgba(255,255,255,.08);border-radius:4px;width:82px;
    display:inline-block;vertical-align:middle;overflow:hidden;}
  .cbar>i{display:block;height:100%;background:linear-gradient(90deg,var(--accent),var(--good));}
  /* evidence / detail */
  .ev{font-size:12px;color:var(--ink-3);text-align:left !important;}
  .ev b{color:var(--ink-2);}
  .tr-line{color:var(--ink-3);padding:2px 0;font-size:12px;}
  .charts{display:flex;gap:26px;flex-wrap:wrap;padding:8px 4px;}
  .chart .lbl{color:var(--ink-3);font-size:10.5px;text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px;}
  /* live header + status dot */
  .livehead{padding:12px 20px;display:flex;gap:14px;align-items:center;flex-wrap:wrap;border-bottom:1px solid var(--line);}
  .livehead b{color:var(--ink);font-size:13px;}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--good);display:inline-block;
    box-shadow:0 0 0 3px rgba(52,208,106,.16);}
  /* alerts feed */
  .feed{padding:14px 20px;}
  .alert{border:1px solid var(--line);border-left:2px solid var(--warn);border-radius:7px;
    padding:9px 12px;margin:7px 0;background:var(--panel);font-size:12.5px;}
  .alert .t{color:var(--ink-3);font-size:11px;}
  .alert.spoof{border-left-color:var(--crit);}
  tr.hot td{background:rgba(239,83,80,.06);}
  /* F&O regime labels — reserved status palette + accent; always with text */
  .rg{padding:2px 8px;border-radius:6px;font-size:11px;font-weight:600;white-space:nowrap;letter-spacing:.02em;}
  .rg-LONG_BUILDUP{background:var(--good-bg);color:var(--good);}
  .rg-SHORT_BUILDUP{background:var(--crit-bg);color:var(--crit);}
  .rg-SHORT_COVERING{background:var(--accent-dim);color:#7ab4f2;}
  .rg-LONG_UNWINDING{background:var(--serious-bg);color:var(--serious);}
  .rg-NEUTRAL,.rg-null,.rg-{background:rgba(255,255,255,.06);color:var(--ink-3);}
  .rg-EXPIRY_SKIP{background:rgba(255,255,255,.05);color:var(--ink-3);}
  /* regime history strip (categorical over time; legend + hover carry identity) */
  .strip{display:flex;gap:2px;flex-wrap:wrap;margin:4px 0 2px;}
  .cell{width:11px;height:16px;border-radius:2px;background:#2c2c2a;}
  .cell.c-LONG_BUILDUP{background:var(--good);}
  .cell.c-SHORT_BUILDUP{background:var(--crit);}
  .cell.c-SHORT_COVERING{background:var(--accent);}
  .cell.c-LONG_UNWINDING{background:var(--serious);}
  .cell.c-NEUTRAL{background:#4a4a46;}
  .cell.c-EXPIRY_SKIP{background:repeating-linear-gradient(45deg,#33332f,#33332f 2px,#1a1a19 2px,#1a1a19 4px);}
  .fo-legend{display:inline-flex;gap:12px;flex-wrap:wrap;font-size:11px;color:var(--ink-3);align-items:center;}
  .fo-legend span{display:inline-flex;align-items:center;}
  .fo-legend i{width:10px;height:10px;border-radius:2px;display:inline-block;margin-right:4px;}
  .foML{margin-left:auto;}
  /* OI trend chart (single series, one axis) */
  .oichart{width:100%;max-width:640px;height:150px;display:block;}
  .oichart .grid{stroke:var(--line);stroke-width:1;}
  .oichart .oiarea{fill:var(--accent);opacity:.12;}
  .oichart .oiline{fill:none;stroke:var(--accent);stroke-width:2;stroke-linejoin:round;}
  .oichart text{fill:var(--ink-3);font-size:10px;}
  .oichart .hit{fill:transparent;}
  .fo-strikes{display:flex;gap:26px;flex-wrap:wrap;margin-top:4px;}
  .fo-strikes table{width:auto;}
  .fo-strikes td,.fo-strikes th{padding:3px 10px;}
  /* Lightweight Charts wrapper + marker tooltip */
  .lwc-wrap{width:100%;min-height:340px;margin:4px 0 12px;}
  .lwc-tip{position:absolute;z-index:20;pointer-events:none;background:var(--panel);
    border:1px solid var(--line-2);border-radius:6px;padding:6px 9px;font-size:11px;
    color:var(--ink-2);max-width:250px;line-height:1.5;box-shadow:0 4px 14px rgba(0,0,0,.45);}
  .lwc-tip b{color:var(--ink);}
  .lwc-tip hr{border:none;border-top:1px solid var(--line);margin:4px 0;}
  .lwc-mk{display:inline-block;padding:0 5px;border-radius:4px;font-size:10px;font-weight:600;}
  .lwc-VOL_SPIKE{background:var(--warn-bg);color:var(--warn);}
  .lwc-STATE_TRANSITION{background:var(--accent-dim);color:#7ab4f2;}
  .lwc-BID_STACK{background:var(--serious-bg);color:var(--serious);}
  .lwc-CATALYST_NOTE{background:rgba(255,255,255,.08);color:var(--ink-3);}
  /* Brain deep-dive: chart + transition side panel */
  .brain-detail{display:flex;gap:16px;flex-wrap:wrap;align-items:flex-start;}
  .brain-chartcol{flex:1 1 460px;min-width:0;}
  .brain-lwc{min-height:260px;}
  .brain-side{flex:0 0 300px;max-width:340px;background:#121211;border:1px solid var(--line);
    border-radius:8px;padding:10px 12px;align-self:stretch;}
  .tp-row{border-left:2px solid var(--line-2);padding:2px 0 6px 8px;margin:6px 0;}
  .tp-reason{color:var(--ink-2);font-size:12px;margin-top:3px;}
  .tp-json{background:#0d0d0c;border:1px solid var(--line);border-radius:6px;padding:8px;
    font-size:11px;color:var(--ink-2);overflow:auto;max-height:260px;white-space:pre;
    font-family:ui-monospace,"SF Mono",Consolas,monospace;}
  #live,#brain,#volscan,#n500,#structural,#fo{display:none;}
</style></head>
<body>
<div class="appbar">
  <div class="brand">
    <div class="mark">M</div>
    <div>
      <h1>MKTMKR · NSE Structural Screener</h1>
      <div class="tag">accumulation · live depth · operability — a screen, never "manipulation" and never "buy"</div>
    </div>
  </div>
  <div class="kpis" id="kpis"></div>
</div>
<div class="tabs">
  <div class="tab on" data-tab="screen">Screen (EOD)</div>
  <div class="tab" data-tab="live">Live depth</div>
  <div class="tab" data-tab="brain">Brain</div>
  <div class="tab" data-tab="volscan">Vol surge (N500)</div>
  <div class="tab" data-tab="n500">N500 Momentum</div>
  <div class="tab" data-tab="structural">Structural</div>
  <div class="tab" data-tab="fo">F&amp;O Positioning</div>
</div>

<div id="screen">
  <div class="sub" id="meta" style="padding:8px 22px 0"></div>
  <div class="bar">
    <button class="f on" data-f="all">All</button>
    <button class="f" data-f="accumulation">Delivery-confirmed</button>
    <button class="f" data-f="churn">Rebalance / churn (FP)</button>
    <button class="f" data-f="other">Other</button>
    <input id="q" placeholder="search symbol…" autocomplete="off">
    <span class="sub" id="count"></span>
  </div>
  <table id="t">
    <thead><tr>
      <th data-k="rank">#</th><th data-k="symbol">Symbol</th>
      <th data-k="volume_z">volume_z</th><th data-k="delivery_jump">delivery_jump</th>
      <th data-k="pv_divergence">pv_divergence</th><th data-k="composite">composite</th>
      <th data-k="category">tag</th>
    </tr></thead>
    <tbody id="b"></tbody>
  </table>
  <div class="foot">Click any row to expand recent price / volume / delivery. Data: NSE bhavcopy.</div>
</div>

<div id="live">
  <div class="livehead">
    <span><span class="dot" id="livedot"></span> <b>Live depth</b></span>
    <span class="sub" id="livestatus">waiting for ticker…</span>
  </div>
  <div class="feed">
    <div class="sub" style="margin-bottom:6px">Alerts (newest first) — temporal flags = order-book dynamics, not snapshots</div>
    <div id="alertfeed"></div>
  </div>
  <div class="feed">
    <div class="sub" style="margin-bottom:6px">Bid-heavy order books (more buyers than sellers) — <span id="bidheavycount"></span>, sorted by OBI</div>
    <table>
      <thead><tr><th>Symbol</th><th>ltp</th><th>obi</th><th>bidder_div</th><th>persist</th></tr></thead>
      <tbody id="bidheavyb"></tbody>
    </table>
  </div>
  <div class="feed">
    <div class="sub" style="margin-bottom:6px">All streaming names</div>
    <table id="livetable">
      <thead><tr>
        <th>Symbol</th><th>ltp</th><th>obi</th><th>bidder_div</th>
        <th>persist</th><th>flicker</th><th>withdraw</th><th>flags</th>
      </tr></thead>
      <tbody id="liveb"></tbody>
    </table>
  </div>
  <div class="foot">Auto-refreshes every 3s while this tab is open. Populated by <code>ticker.py</code> during market hours.</div>
</div>

<div id="brain">
  <div class="livehead">
    <span><b>Brain — tracked scripts</b></span>
    <span class="sub" id="brainstatus"></span>
  </div>
  <div class="sub warn" style="padding:0 22px 8px">FLAGGED = high-conviction watch candidate, never "confirmed". EOD and live evidence shown separately. Thresholds UNTUNED.</div>
  <table id="braintable">
    <thead><tr>
      <th>State</th><th>Symbol</th><th>Confidence</th>
      <th>EOD evidence (gate)</th><th>Live evidence (confirm)</th>
      <th>days</th><th>last update</th>
    </tr></thead>
    <tbody id="brainb"></tbody>
  </table>
  <div class="foot">Click a row for its transition history. Auto-refreshes every 5s. State store: stock_state / state_transitions.</div>
</div>

<div id="volscan">
  <div class="livehead">
    <span><b>Nifty 500 volume surge</b></span>
    <span class="sub" id="volstatus">no scan saved yet</span>
    <button class="f" id="volrefresh">Re-run scan</button>
  </div>
  <div class="sub warn" style="padding:0 22px 8px">
    Filters: today's volume &gt; 5-day average AND today &minus; previous day &gt; 1,000,000 shares AND open &gt; previous close (gap-up).
    A volume surge alone is NOT accumulation — news/results/blocks/index flows look identical; delivery % (next bhavcopy) separates them.
  </div>
  <table>
    <thead><tr>
      <th>Symbol</th><th>today vol</th><th>5d avg</th><th>prev day</th>
      <th>jump vs prev</th><th>× avg</th><th>open</th><th>prev close</th><th>gap %</th><th>ltp</th>
    </tr></thead>
    <tbody id="volb"></tbody>
  </table>
  <div class="foot">Live mode during market hours (needs valid token); otherwise latest bhavcopy session. Re-run fetches ~6 bhavcopy files (may take ~15s).</div>
</div>

<div id="n500">
  <div class="livehead">
    <span><b>N500 Momentum</b> <span class="pill other">momentum scanner — separate from Screen/Brain</span></span>
    <span class="sub" id="n500status"></span>
    <button class="f" id="n500refresh">Re-scan live</button>
    <button class="f" id="n500export">⬇ Export Excel</button>
  </div>
  <div class="sub warn" style="padding:0 22px 8px">
    Three legs, all pass: yesterday's volume &gt; 5-session avg (incl. spike day) · yesterday's turnover &ge; ₹20 Cr · live LTP &gt; yesterday's close.
    Liquid names with a continuing move — NOT a manipulation signal.
  </div>
  <table>
    <thead><tr>
      <th>Symbol</th><th>spike ×</th><th>turnover (Cr)</th><th>prev close</th><th>ltp</th><th>% &gt; close</th>
    </tr></thead>
    <tbody id="n500b"></tbody>
  </table>
  <div class="foot">
    <span id="n500toggle" style="cursor:pointer;color:#58a6ff">▸ show EOD shortlist (<span id="n500slcount">0</span> names)</span>
    <div id="n500shortlist" style="display:none;margin-top:8px"></div>
  </div>
</div>

<div id="structural">
  <div class="livehead">
    <span><b>Structural / operability</b> <span class="pill other">front gate — watch-pool filter, NOT a suspicion label</span></span>
    <span class="sub" id="structstatus"></span>
    <input id="structq" placeholder="filter symbol…" autocomplete="off">
  </div>
  <div class="sub warn" style="padding:0 22px 8px">
    Operability = structurally cheap to operate (tight float · promoter-heavy · no institutional counterweight · recent pref-allotment). Quarterly, STALE BY DESIGN (quarter-tagged). holder_explosion is a SEPARATE distribution signal. Weights UNTUNED. Click a row for the quarter trend + events + deals.
  </div>
  <table id="structtable">
    <thead><tr>
      <th>Symbol</th><th>operability</th><th>promoter%</th><th>inst%</th><th>public%</th><th>holders</th><th>Δholders q/q</th><th>quarter</th>
    </tr></thead>
    <tbody id="structb"></tbody>
  </table>
  <div class="foot">Legs: float_tightness · promoter_conc · institution_absence · alloty_flag. Source: shareholding / corp_events / bulk_block_deals tables.</div>
</div>

<div id="fo">
  <div class="livehead">
    <span><b>F&amp;O Positioning</b> <span class="pill other">OI regimes · positioning context, NOT a prediction</span></span>
    <span class="sub" id="fostatus"></span>
    <span class="sub" id="fofii"></span>
    <button class="f" id="forefresh">Re-scan</button>
    <input id="foq" placeholder="filter underlying…" autocomplete="off">
  </div>
  <div class="bar">
    <button class="f on" data-ff="all">All</button>
    <button class="f" data-ff="LONG_BUILDUP">Long buildup</button>
    <button class="f" data-ff="SHORT_BUILDUP">Short buildup</button>
    <button class="f" data-ff="unwind">Unwinds</button>
    <button class="f" data-ff="confirmed">Delivery-confirmed</button>
    <span class="fo-legend foML" id="folegend"></span>
  </div>
  <table id="fotable">
    <thead><tr>
      <th>#</th><th>underlying</th><th>regime</th><th>streak</th><th>OI %ile</th><th>PCR</th><th>deliv_z</th><th>confirmed</th>
    </tr></thead>
    <tbody id="fob"></tbody>
  </table>
  <div class="foot">Regime via rollover-robust total-OI delta (expiry-window days are skipped, not broken). Rank = persistence × OI-percentile × delivery-confirmed (UNTUNED placeholder). Delivery-fusion uses the cash-market delivery_jump. Click a row for OI trend + regime history + PCR / max-OI strikes.<br><b>Backtest (6mo, point-in-time):</b> raw regimes show ≈ no forward edge; persistence &amp; delivery-confirmation add only a <b>small, sub-transaction-cost</b> directional tilt (strongest: persistent/confirmed SHORT buildups ~55–59% 5-day hit). This is positioning <b>context, NOT a prediction</b>.</div>
</div>

<script>
const DATA = __DATA__;
const META = __META__;
// Lazy-load the charting library ONLY when a chart is first opened, so tabs that
// never chart pay nothing (the 196KB lib no longer blocks page load).
let _chartsLoad = null;
function ensureCharts() {
  if (_chartsLoad) return _chartsLoad;
  _chartsLoad = new Promise((resolve, reject) => {
    const s1 = document.createElement("script");
    s1.src = "/static/lightweight-charts.standalone.production.js";
    s1.onload = () => {
      const s2 = document.createElement("script");
      s2.src = "/static/charts.js?v=5";   // cache-bust: force fresh fetch past any stale cached copy
      s2.onload = () => resolve(window.MMCharts);
      s2.onerror = () => reject(new Error("charts.js failed to load"));
      document.head.appendChild(s2);
    };
    s1.onerror = () => reject(new Error("chart library failed to load"));
    document.head.appendChild(s1);
  });
  return _chartsLoad;
}
let filter = "all", sortK = "composite", sortDir = -1, query = "", liveTimer = null, brainTimer = null, n500Data = null, brainData = null;

document.getElementById("meta").textContent =
  `As of ${META.date ?? "n/a"} · ${META.n} names · ` +
  `${META.accumulation} delivery-confirmed · ${META.churn} rebalance/churn · ${META.other} other`;

function fmt(v, signed) {
  if (v === null || v === undefined) return '<span class="mut">–</span>';
  const cls = v > 0 ? "pos" : v < 0 ? "neg" : "mut";
  return `<span class="${cls}">${(signed && v > 0 ? "+" : "") + v.toFixed(2)}</span>`;
}
function flagPills(s) {
  if (!s) return "";
  return s.split(",").filter(Boolean).map(f => `<span class="pill flag">${f}</span>`).join(" ");
}

/* ---------- Screen tab ---------- */
function visible() {
  let r = DATA.filter(d => filter === "all" || d.category === filter);
  if (query) r = r.filter(d => d.symbol.toLowerCase().includes(query));
  r.sort((a,b) => {
    let x=a[sortK], y=b[sortK];
    if (x===null) x=-1e9; if (y===null) y=-1e9;
    if (typeof x === "string") return sortDir * x.localeCompare(y);
    return sortDir * (x - y);
  });
  return r;
}
function render() {
  const rows = visible();
  document.getElementById("count").textContent = `${rows.length} shown`;
  document.getElementById("b").innerHTML = rows.map(d => `
    <tr class="row" data-sym="${d.symbol}">
      <td class="mut">${d.rank ?? ""}</td><td><b>${d.symbol}</b></td>
      <td>${fmt(d.volume_z,true)}</td><td>${fmt(d.delivery_jump,true)}</td>
      <td>${fmt(d.pv_divergence,false)}</td><td><b>${fmt(d.composite,false)}</b></td>
      <td><span class="pill ${d.category}">${d.category}</span></td>
    </tr>`).join("");
}
function spark(vals, color, w=260, h=56) {
  const v = vals.filter(x => x !== null);
  if (!v.length) return "<svg></svg>";
  const min=Math.min(...v), max=Math.max(...v), rng=(max-min)||1, n=vals.length;
  const pts = vals.map((x,i)=> x===null ? null :
      `${(i/(n-1)*w).toFixed(1)},${(h-2-(x-min)/rng*(h-6)).toFixed(1)}`).filter(Boolean).join(" ");
  return `<svg width="${w}" height="${h}"><polyline fill="none" stroke="${color}" stroke-width="1.6" points="${pts}"/></svg>`;
}
async function expand(tr) {
  const sym = tr.dataset.sym;
  if (tr.nextElementSibling && tr.nextElementSibling.classList.contains("detail")) {
    tr.nextElementSibling.remove(); return;
  }
  const det = document.createElement("tr");
  det.className = "detail";
  det.innerHTML = `<td colspan="7" class="mut">loading ${sym}…</td>`;
  tr.after(det);
  const c = await (await fetch("/api/candles?symbol="+encodeURIComponent(sym))).json();
  const last = c[c.length-1] || {};
  det.innerHTML = `<td colspan="7">
    <div class="lbl" style="margin:2px 0 0">${sym} — candles · volume · delivery %, annotated with our flags (hover a bar)</div>
    <div class="lwc-wrap"></div>
    <div class="charts">
    <div class="chart"><div class="lbl">close (last ${c.length}) — ${last.close ?? ""}</div>${spark(c.map(x=>x.close),"#58a6ff")}</div>
    <div class="chart"><div class="lbl">volume — ${last.volume?.toLocaleString?.() ?? ""}</div>${spark(c.map(x=>x.volume),"#bc8cff")}</div>
    <div class="chart"><div class="lbl">delivery % — ${last.delivery_pct ?? ""}</div>${spark(c.map(x=>x.delivery_pct),"#3fb950")}</div>
  </div></td>`;
  const wrap = det.querySelector(".lwc-wrap");
  ensureCharts()
    .then(MM => MM.createSymbolChart(wrap, sym, {days:250, height:340}))
    .catch(e => { wrap.innerHTML = `<div class="sub" style="padding:8px">chart error: ${e.message}</div>`; });
}

/* ---------- Live tab ---------- */
async function pollLive() {
  let d;
  try { d = await (await fetch("/api/live")).json(); } catch(e) { return; }
  const t = new Date().toLocaleTimeString();
  document.getElementById("livestatus").textContent =
    `${d.ticks.length} names streaming · ${d.total_ticks} ticks logged · ${d.alerts.length} alerts · updated ${t}`;
  document.getElementById("livedot").style.background = d.ticks.length ? "#3fb950" : "#6e7681";

  document.getElementById("alertfeed").innerHTML = d.alerts.length ? d.alerts.map(a => {
    const spoof = (a.message||"").includes("spoof") || (a.message||"").includes("flicker") || a.stack_tag === "pulled";
    const tm = (a.ts||"").replace("T"," ").slice(0,19);
    const badges = [];
    if (a.alert_type && a.alert_type !== "live") badges.push(`<span class="pill flag">${a.alert_type}</span>`);
    if (a.stack_tag) badges.push(`<span class="pill ${a.stack_tag==="pulled"?"churn":"accumulation"}">${a.stack_tag}</span>`);
    if (a.severity != null) badges.push(`<span class="pill other">sev ${(+a.severity).toFixed(1)}</span>`);
    return `<div class="alert ${spoof?"spoof":""}"><span class="t">${tm}</span> &nbsp; <b>${a.symbol??""}</b> ${badges.join(" ")} — ${a.message??""}</div>`;
  }).join("") : `<div class="sub mut">No alerts yet. Start <code>ticker.py</code> during market hours.</div>`;

  // bid-heavy: order books with more buy qty than sell (OBI > 0), strongest first
  const bidHeavy = d.ticks.filter(x => x.obi != null && x.obi > 0)
                          .sort((a, b) => b.obi - a.obi);
  document.getElementById("bidheavycount").textContent = `${bidHeavy.length} names`;
  document.getElementById("bidheavyb").innerHTML = bidHeavy.length ? bidHeavy.map(x =>
    `<tr><td><b>${x.symbol ?? x.instrument_token}</b></td><td>${x.last_price ?? ""}</td>
     <td>${fmt(x.obi, true)}</td><td>${fmt(x.bidder_div, true)}</td>
     <td>${fmt(x.bidder_div_persistence, false)}</td></tr>`).join("")
    : `<tr><td colspan="5" class="mut">No bid-heavy names right now.</td></tr>`;

  document.getElementById("liveb").innerHTML = d.ticks.map(x => {
    const hot = x.temporal_flags ? "hot" : "";
    return `<tr class="${hot}"><td><b>${x.symbol??x.instrument_token}</b></td>
      <td>${x.last_price ?? ""}</td><td>${fmt(x.obi,true)}</td><td>${fmt(x.bidder_div,true)}</td>
      <td>${fmt(x.bidder_div_persistence,false)}</td><td>${fmt(x.bid_orders_flicker,false)}</td>
      <td>${fmt(x.max_bid_withdrawal,false)}</td><td>${flagPills(x.temporal_flags) || '<span class="mut">–</span>'}</td></tr>`;
  }).join("");
}
/* ---------- Brain tab ---------- */
function evChips(o, keys) {
  if (!o) return '<span class="mut">—</span>';
  return keys.filter(k => o[k] !== undefined && o[k] !== null)
    .map(k => `<b>${k}</b> ${typeof o[k] === "number" ? (+o[k]).toFixed(2) : o[k]}`).join("  ");
}
async function expandBrain(tr) {
  if (tr.nextElementSibling && tr.nextElementSibling.classList.contains("trow")) {
    tr.nextElementSibling.remove(); return;
  }
  const sym = tr.dataset.sym;
  const det = document.createElement("tr"); det.className = "trow";
  det.innerHTML = `<td colspan="7" class="mut">loading ${sym}…</td>`;
  tr.after(det);
  const h = await (await fetch("/api/transitions?symbol=" + encodeURIComponent(sym))).json();
  const hist = h.length ? h.map(t =>
    `<div class="tr-line">${new Date(t.ts*1000).toLocaleString()} &nbsp; `
    + `${t.from_state ?? "UNIVERSE"} → <b>${t.to_state}</b> `
    + `(conf ${t.confidence==null?"–":(+t.confidence).toFixed(2)}) — ${t.reason ?? ""}</div>`).join("")
    : '<div class="sub">no transitions</div>';
  det.innerHTML = `<td colspan="7"><div class="brain-detail">
    <div class="brain-chartcol">
      <div class="lbl">${sym} — price with state-transition markers (click a ● marker)</div>
      <div class="lwc-wrap brain-lwc"></div>
      <div class="lbl" style="margin-top:6px">transition history</div>${hist}
    </div>
    <div class="brain-side"><div class="sub">Click a state-transition marker on the chart to see its reason + evidence.</div></div>
  </div></td>`;
  const side = det.querySelector(".brain-side");
  const evidence = (brainData && (brainData.stocks||[]).find(s => s.symbol === sym)) || null;
  const wrap = det.querySelector(".brain-lwc");
  ensureCharts().then(MM => MM.createSymbolChart(wrap, sym, {
      days:150, height:260, volume:false, delivery:false, markerTypes:["STATE_TRANSITION"],
      onMarkerClick: (ms, time) => showTransitionPanel(side, sym, ms, time, evidence),
    })).catch(e => { wrap.innerHTML = `<div class="sub" style="padding:8px">chart error: ${e.message}</div>`; });
}
function _escapeHtml(s){ return String(s).replace(/[&<>]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;"}[c])); }
function showTransitionPanel(side, sym, ms, time, evidence){
  const trs = ms.filter(m => m.type === "STATE_TRANSITION").map(m => {
    const txt = m.text || ""; const ix = txt.indexOf(": ");
    const arrow = (ix >= 0 ? txt.slice(0, ix) : txt).replace(/^None/, "UNIVERSE");
    return { arrow, to_state: m.to_state, reason: ix >= 0 ? txt.slice(ix + 2) : "", conf: m.severity };
  });
  let html = `<div class="lbl">${sym} · ${time}</div>`;
  html += trs.map(t => `<div class="tp-row">
    <span class="st st-${t.to_state}">${t.arrow}</span>
    ${t.conf!=null?`<span class="sub"> conf ${(+t.conf).toFixed(2)}</span>`:""}
    <div class="tp-reason">${_escapeHtml(t.reason)}</div></div>`).join("");
  if (evidence){
    const ev = {};
    if (evidence.eod) ev.eod = evidence.eod;
    if (evidence.live) ev.live = evidence.live;
    if (evidence.structural_json){ try { ev.structural = JSON.parse(evidence.structural_json); } catch(e){} }
    if (Object.keys(ev).length)
      html += `<div class="lbl" style="margin-top:8px">evidence json (current state — EOD/live/structural kept separate)</div>`
        + `<pre class="tp-json">${_escapeHtml(JSON.stringify(ev, null, 2))}</pre>`;
  }
  side.innerHTML = html;
}
async function pollBrain() {
  let d;
  try { d = await (await fetch("/api/brain")).json(); } catch(e) { return; }
  brainData = d;
  const order = ["FLAGGED","WATCHING","CANDIDATE","COOLING","EXPIRED"];
  document.getElementById("brainstatus").textContent =
    order.filter(s => d.counts[s]).map(s => `${d.counts[s]} ${s}`).join(" · ")
    + ` · updated ${new Date().toLocaleTimeString()}`;
  document.getElementById("brainb").innerHTML = d.stocks.map(s => {
    const conf = s.confidence ?? 0;
    const eod = s.eod ? (s.eod.pattern === "hfcl_base"
        ? evChips(s.eod, ["base_score","vol_build","absorb_days","delivery_pct","net60"])
        : evChips(s.eod, ["composite","volume_z","delivery_jump","pv_divergence"]))
      : (s.eod_score != null ? `<b>score</b> ${(+s.eod_score).toFixed(2)}` : '<span class="mut">—</span>');
    const live = evChips(s.live, ["obi","bidder_div","confirm_ticks","confirm_span_s","bid_stack_severity"]);
    return `<tr class="row" data-sym="${s.symbol}">
      <td><span class="st st-${s.state}">${s.state}</span></td>
      <td><b>${s.symbol}</b></td>
      <td><span class="cbar"><i style="width:${Math.round(conf*100)}%"></i></span> ${conf.toFixed(2)}</td>
      <td class="ev">${eod}</td>
      <td class="ev">${live}</td>
      <td>${s.days_in_state ?? 0}</td>
      <td class="mut">${s.last_update_ts ? new Date(s.last_update_ts*1000).toLocaleDateString() : ""}</td>
    </tr>`;
  }).join("") || `<tr><td colspan="7" class="mut">No tracked scripts. Run brain promotion first.</td></tr>`;
}

/* ---------- Vol surge tab ---------- */
function renderVolscan(d) {
  const m = d.meta;
  document.getElementById("volstatus").textContent = m
    ? `${m.n_pass} of ${m.n_universe} pass · today = ${m.today} (${m.mode}) · ran ${m.ran_at}`
    : "no scan saved yet — hit Re-run scan";
  document.getElementById("volb").innerHTML = (d.rows && d.rows.length) ? d.rows.map(r => `
    <tr><td><b>${r.symbol}</b></td>
      <td>${r.today_vol.toLocaleString()}</td><td>${r.avg5.toLocaleString()}</td>
      <td>${r.prev_vol.toLocaleString()}</td>
      <td class="pos">+${r.jump.toLocaleString()}</td>
      <td><b>${r.x_avg ?? ""}×</b></td>
      <td>${r.open ?? ""}</td><td>${r.prev_close ?? ""}</td>
      <td class="pos">${r.gap_pct != null ? "+" + r.gap_pct.toFixed(1) + "%" : ""}</td>
      <td>${r.ltp ?? '<span class="mut">–</span>'}</td></tr>`).join("")
    : `<tr><td colspan="10" class="mut">No results — run the scan.</td></tr>`;
}
async function pollVolscan(refresh) {
  const btn = document.getElementById("volrefresh");
  if (refresh) { btn.disabled = true; btn.textContent = "scanning… (~15s)"; }
  try {
    const d = await (await fetch("/api/volscan" + (refresh ? "?refresh=1" : ""))).json();
    renderVolscan(d);
  } catch(e) {
    document.getElementById("volstatus").textContent = "scan failed — see server console";
  }
  btn.disabled = false; btn.textContent = "Re-run scan";
}
document.getElementById("volrefresh").onclick = () => pollVolscan(true);

/* ---------- N500 Momentum tab ---------- */
function renderN500(d) {
  n500Data = d;
  document.getElementById("n500status").textContent = d.scan_ts
    ? `${d.hits.length} live hits · scan ${d.scan_ts} · yesterday ${d.scan_date}`
    : (d.scan_date ? `shortlist ${d.n_shortlist} (yesterday ${d.scan_date}) — hit "Re-scan live"` : "no scan yet");
  document.getElementById("n500b").innerHTML = (d.hits && d.hits.length) ? d.hits.map(h => `
    <tr><td><b>${h.symbol}</b></td><td><b>${(+h.spike_ratio).toFixed(2)}×</b></td>
      <td>${(h.turnover/1e7).toFixed(1)}</td><td>${(+h.close_yday).toFixed(2)}</td>
      <td>${(+h.ltp).toFixed(2)}</td>
      <td class="pos">+${(+h.pct_above_close).toFixed(1)}%</td></tr>`).join("")
    : `<tr><td colspan="6" class="mut">${d.error ? "scan error: "+d.error : "No live hits yet — hit Re-scan live (needs valid token + open market)."}</td></tr>`;
  document.getElementById("n500slcount").textContent = d.n_shortlist;
  document.getElementById("n500shortlist").innerHTML = (d.shortlist||[]).map(s =>
    `<span class="pill other" style="margin:2px;display:inline-block">${s.symbol} ${(+s.spike_ratio).toFixed(2)}×</span>`).join(" ");
}
async function pollN500(refresh) {
  const btn = document.getElementById("n500refresh");
  if (refresh) { btn.disabled = true; btn.textContent = "scanning… (~15s)"; }
  try {
    const r = await fetch("/api/n500" + (refresh?"?refresh=1":""));
    if (!r.ok) throw new Error("HTTP " + r.status);
    const d = await r.json();
    renderN500(d);
    if (refresh && d.error) document.getElementById("n500status").textContent = "scan error: " + d.error;
  } catch(e) {
    document.getElementById("n500status").textContent = "request failed: " + e.message;
  } finally {
    btn.disabled = false; btn.textContent = "Re-scan live";
  }
}
document.getElementById("n500refresh").onclick = () => pollN500(true);
function exportN500() {
  const rows = (n500Data && n500Data.hits) || [];
  if (!rows.length) { alert("No hits to export — run a scan first."); return; }
  const cols = ["Symbol","Spike (x)","Turnover (Rs Cr)","Prev Close","LTP","% Above Close"];
  const line = a => a.map(v => /[",\n]/.test(""+v) ? '"'+(""+v).replace(/"/g,'""')+'"' : v).join(",");
  const csv = [line(cols)].concat(rows.map(h => line([
    h.symbol, (+h.spike_ratio).toFixed(2), (h.turnover/1e7).toFixed(2),
    (+h.close_yday).toFixed(2), (+h.ltp).toFixed(2), (+h.pct_above_close).toFixed(2)
  ]))).join("\r\n");
  const ts = (n500Data.scan_ts || "scan").replace(/[: ]/g,"-");
  const blob = new Blob(["﻿"+csv], {type:"text/csv;charset=utf-8;"});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "n500_momentum_" + ts + ".csv";
  document.body.appendChild(a); a.click(); a.remove();
  URL.revokeObjectURL(a.href);
}
document.getElementById("n500export").onclick = exportN500;
document.getElementById("n500toggle").onclick = () => {
  const el = document.getElementById("n500shortlist");
  const show = el.style.display === "none";
  el.style.display = show ? "block" : "none";
  document.getElementById("n500toggle").firstChild.textContent = show ? "▾ hide EOD shortlist (" : "▸ show EOD shortlist (";
};

/* ---------- Structural tab ---------- */
let structData = null;
function renderStruct() {
  if (!structData) return;
  const q = (document.getElementById("structq").value || "").toLowerCase().trim();
  let rows = structData.stocks.filter(s => !q || s.symbol.toLowerCase().includes(q));
  document.getElementById("structstatus").textContent =
    `${structData.operable} operable (>= ${structData.cutoff}) of ${structData.stocks.length} · ${rows.length} shown`;
  document.getElementById("structb").innerHTML = rows.slice(0, 120).map(s => {
    const op = s.operability ?? 0;
    const opCls = op >= structData.cutoff ? "accumulation" : "other";
    const he = s.holder_explosion ?? 0;
    return `<tr class="row" data-sym="${s.symbol}">
      <td><b>${s.symbol}</b></td>
      <td><span class="pill ${opCls}">${op.toFixed(2)}</span></td>
      <td>${s.promoter_pct ?? '<span class="mut">–</span>'}</td>
      <td>${s.inst_pct ?? ""}</td><td>${s.public_pct ?? ""}</td>
      <td>${s.n_holders ? s.n_holders.toLocaleString() : ""}</td>
      <td class="${he>0.15?'neg':'mut'}">${(he*100).toFixed(0)}%</td>
      <td class="mut">${s.quarter ?? ""}</td></tr>`;
  }).join("") || `<tr><td colspan="8" class="mut">No structural data — run the shareholding ingestion.</td></tr>`;
}
async function expandStruct(tr) {
  if (tr.nextElementSibling && tr.nextElementSibling.classList.contains("detail")) {
    tr.nextElementSibling.remove(); return;
  }
  const sym = tr.dataset.sym;
  const det = document.createElement("tr"); det.className = "detail";
  det.innerHTML = `<td colspan="8" class="mut">loading ${sym}…</td>`; tr.after(det);
  const d = await (await fetch("/api/structural_detail?symbol=" + encodeURIComponent(sym))).json();
  const c = d.components || {};
  const legs = `<div class="sub">operability ${d.operability?.toFixed(2) ?? "–"} = `
    + `float_tightness ${(c.float_tightness??0).toFixed(2)} · promoter_conc ${(c.promoter_conc??0).toFixed(2)} · `
    + `institution_absence ${(c.institution_absence??0).toFixed(2)} · alloty_flag ${c.alloty_flag??0}`
    + ` &nbsp;|&nbsp; holder_explosion (separate) ${((d.holder_explosion??0)*100).toFixed(0)}% q/q</div>`;
  const sh = (d.shareholding||[]);
  const shTable = sh.length ? `<table style="margin:6px 0"><thead><tr><th>quarter</th><th>promoter</th><th>FII</th><th>DII</th><th>public</th><th>holders</th></tr></thead><tbody>`
    + sh.slice(-8).map(r => `<tr><td>${r.quarter}</td><td>${r.promoter_pct??""}</td><td>${r.fii_pct??""}</td><td>${r.dii_pct??""}</td><td>${r.public_pct??""}</td><td>${r.n_public_shareholders?r.n_public_shareholders.toLocaleString():""}</td></tr>`).join("")
    + `</tbody></table>` : '<div class="mut">no shareholding trend</div>';
  const ev = (d.events||[]).filter(e => e.category !== "OTHER").slice(0,6);
  const evHtml = ev.length ? ev.map(e => `<div class="tr-line"><span class="pill flag">${e.category}</span> ${e.event_date} — ${e.headline}</div>`).join("") : '<span class="mut">no classified events</span>';
  const dl = (d.deals||[]).slice(0,6);
  const dlHtml = dl.length ? dl.map(x => `<div class="tr-line">${x.deal_date} <b>${x.deal_type}</b> ${x.client_name} — ${x.qty?x.qty.toLocaleString():""} @ ${x.price??""}</div>`).join("") : '<span class="mut">no bulk/block deals</span>';
  det.innerHTML = `<td colspan="8">${legs}
    <div class="charts"><div class="chart"><div class="lbl">shareholding trend</div>${shTable}</div></div>
    <div class="sub" style="margin-top:6px">recent events</div>${evHtml}
    <div class="sub" style="margin-top:6px">recent bulk/block deals</div>${dlHtml}</td>`;
}
async function pollStruct() {
  try { structData = await (await fetch("/api/structural")).json(); renderStruct(); }
  catch(e) { document.getElementById("structstatus").textContent = "failed — see server console"; }
}
document.getElementById("structq").oninput = renderStruct;
document.getElementById("structb").onclick = e => { const tr = e.target.closest("tr.row"); if (tr) expandStruct(tr); };

/* ---------- F&O Positioning tab ---------- */
let foData = null, foFilter = "all", foQuery = "";
const RG_LABEL = {LONG_BUILDUP:"Long buildup", SHORT_BUILDUP:"Short buildup",
  SHORT_COVERING:"Short covering", LONG_UNWINDING:"Long unwinding",
  NEUTRAL:"Neutral", EXPIRY_SKIP:"Expiry skip"};
function foLegendHtml(){
  return [["LONG_BUILDUP","Long buildup"],["SHORT_BUILDUP","Short buildup"],
    ["SHORT_COVERING","Short covering"],["LONG_UNWINDING","Long unwinding"],
    ["NEUTRAL","Neutral"],["EXPIRY_SKIP","Expiry"]]
    .map(([k,l])=>`<span><i class="cell c-${k}"></i>${l}</span>`).join("");
}
function foFiiHtml(){
  const p = foData && foData.participant && foData.participant.fii;
  if (!p || p.index_fut_net==null) return "";
  const cls = p.index_fut_net<0?"neg":p.index_fut_net>0?"pos":"mut";
  const chg = p.index_fut_net_chg!=null ? ` (${p.index_fut_net_chg>0?"+":""}${Math.round(p.index_fut_net_chg).toLocaleString()})` : "";
  return `FII index-fut <span class="${cls}">${Math.round(p.index_fut_net).toLocaleString()} · ${p.direction_index_fut}</span>${chg}`;
}
function fmtOi(v){
  if (v==null) return "–";
  const a=Math.abs(v);
  if (a>=1e7) return (v/1e7).toFixed(1)+"Cr";
  if (a>=1e5) return (v/1e5).toFixed(1)+"L";
  if (a>=1e3) return (v/1e3).toFixed(1)+"k";
  return ""+Math.round(v);
}
function renderFo(){
  if (!foData) return;
  document.getElementById("folegend").innerHTML = foLegendHtml();
  document.getElementById("fofii").innerHTML = foFiiHtml();
  let rows = foData.rows.filter(r=>{
    if (foFilter==="unwind") return r.regime==="SHORT_COVERING"||r.regime==="LONG_UNWINDING";
    if (foFilter==="confirmed") return !!r.delivery_confirmed;
    if (foFilter!=="all") return r.regime===foFilter;
    return true;
  });
  if (foQuery) rows = rows.filter(r=>r.underlying.toLowerCase().includes(foQuery));
  document.getElementById("fostatus").textContent = `${foData.trade_date ?? "n/a"} · ${rows.length} shown`;
  document.getElementById("fob").innerHTML = rows.map(r=>{
    const pct = r.oi_pctile!=null ? Math.round(r.oi_pctile*100)+"%" : "–";
    const pcr = r.pcr!=null ? r.pcr.toFixed(2) : "–";
    const dz = r.delivery_jump_z!=null ? fmt(r.delivery_jump_z,true) : '<span class="mut">–</span>';
    const conf = r.delivery_confirmed ? '<span class="pill accumulation">✓ confirmed</span>' : "";
    return `<tr class="row" data-ul="${r.underlying}">
      <td>${r.rank}</td><td><b>${r.underlying}</b></td>
      <td><span class="rg rg-${r.regime}">${RG_LABEL[r.regime]||r.regime||"–"}</span></td>
      <td>${r.streak||0}</td><td>${pct}</td><td>${pcr}</td><td>${dz}</td><td>${conf}</td></tr>`;
  }).join("") || '<tr><td colspan="8" class="mut">no rows match</td></tr>';
}
async function pollFo(refresh){
  const btn = document.getElementById("forefresh");
  if (refresh){ btn.disabled=true; btn.textContent="scanning…"; }
  try {
    const r = await fetch("/api/fo"+(refresh?"?refresh=1":""));
    if (!r.ok) throw new Error("HTTP "+r.status);
    foData = await r.json(); renderFo();
  } catch(e){ document.getElementById("fostatus").textContent = "request failed: "+e.message; }
  finally { btn.disabled=false; btn.textContent="Re-scan"; }
}
function oiChartSvg(trend){
  const pts = trend.slice(-120);
  if (pts.length<2) return '<div class="sub">not enough history</div>';
  const W=620,H=150,pl=48,pr=10,pt=10,pb=20, iw=W-pl-pr, ih=H-pt-pb;
  const ois=pts.map(p=>p.total_oi);
  let mn=Math.min(...ois), mx=Math.max(...ois); if (mn===mx){ mn*=0.99; mx*=1.01; }
  const x=i=>pl+iw*i/(pts.length-1), y=v=>pt+ih*(1-(v-mn)/(mx-mn));
  const line=pts.map((p,i)=>(i?"L":"M")+x(i).toFixed(1)+" "+y(p.total_oi).toFixed(1)).join(" ");
  const area=`M${pl} ${(pt+ih).toFixed(1)} `+pts.map((p,i)=>"L"+x(i).toFixed(1)+" "+y(p.total_oi).toFixed(1)).join(" ")+` L${(pl+iw).toFixed(1)} ${(pt+ih).toFixed(1)} Z`;
  let grid="";
  for (let g=0; g<=2; g++){ const v=mn+(mx-mn)*g/2, yy=y(v);
    grid+=`<line class="grid" x1="${pl}" y1="${yy.toFixed(1)}" x2="${pl+iw}" y2="${yy.toFixed(1)}"/>`;
    grid+=`<text x="${pl-6}" y="${(yy+3).toFixed(1)}" text-anchor="end">${fmtOi(v)}</text>`; }
  const xl=`<text x="${pl}" y="${H-6}">${pts[0].date}</text><text x="${pl+iw}" y="${H-6}" text-anchor="end">${pts[pts.length-1].date}</text>`;
  const hits=pts.map((p,i)=>`<circle class="hit" cx="${x(i).toFixed(1)}" cy="${y(p.total_oi).toFixed(1)}" r="7"><title>${p.date} · OI ${Math.round(p.total_oi).toLocaleString()}</title></circle>`).join("");
  return `<svg class="oichart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${grid}<path class="oiarea" d="${area}"/><path class="oiline" d="${line}"/>${xl}${hits}</svg>`;
}
function regimeStripHtml(regime){
  const pts = regime.slice(-60);
  return `<div class="strip">${pts.map(p=>`<div class="cell c-${p.regime}" title="${p.date}: ${RG_LABEL[p.regime]||p.regime||'—'}"></div>`).join("")}</div>`;
}
function foDetailHtml(d){
  const strikes=(arr)=>arr && arr.length?arr.map(([s,o])=>`<tr><td>${s}</td><td>${Math.round(o).toLocaleString()}</td></tr>`).join(""):'<tr><td class="mut" colspan="2">–</td></tr>';
  const pcr = d.pcr!=null ? d.pcr.toFixed(2) : "–";
  return `<div class="chart"><div class="lbl">total OI trend (all expiries)</div>${oiChartSvg(d.trend)}</div>
    <div class="lbl" style="margin-top:8px">regime history (last 60 sessions)</div>${regimeStripHtml(d.regime)}
    <div class="fo-strikes">
      <div><div class="lbl">PCR · near ${d.expiry||"—"}</div><div style="font-size:20px;font-weight:650;color:var(--ink)">${pcr}</div></div>
      <div><div class="lbl">max call OI · resistance</div><table>${strikes(d.max_call_strikes)}</table></div>
      <div><div class="lbl">max put OI · support</div><table>${strikes(d.max_put_strikes)}</table></div>
    </div>`;
}
async function expandFo(tr){
  const nx=tr.nextElementSibling;
  if (nx && nx.classList.contains("detail")){ nx.remove(); return; }
  const d=await (await fetch("/api/fo_detail?underlying="+encodeURIComponent(tr.dataset.ul))).json();
  const det=document.createElement("tr"); det.className="detail";
  det.innerHTML=`<td colspan="8">${foDetailHtml(d)}</td>`;
  tr.after(det);
}
document.getElementById("foq").oninput = e => { foQuery = e.target.value.toLowerCase().trim(); renderFo(); };
document.getElementById("forefresh").onclick = () => pollFo(true);
document.getElementById("fob").onclick = e => { const tr = e.target.closest("tr.row"); if (tr) expandFo(tr); };
document.querySelectorAll("button.f[data-ff]").forEach(btn => btn.onclick = () => {
  document.querySelectorAll("button.f[data-ff]").forEach(b=>b.classList.remove("on"));
  btn.classList.add("on"); foFilter = btn.dataset.ff; renderFo();
});

function showTab(name) {
  for (const id of ["screen","live","brain","volscan","n500","structural","fo"])
    document.getElementById(id).style.display = name===id ? "block" : "none";
  document.querySelectorAll(".tab").forEach(t => t.classList.toggle("on", t.dataset.tab===name));
  if (liveTimer) { clearInterval(liveTimer); liveTimer = null; }
  if (brainTimer) { clearInterval(brainTimer); brainTimer = null; }
  if (name === "live") { pollLive(); liveTimer = setInterval(pollLive, 3000); }
  if (name === "brain") { pollBrain(); brainTimer = setInterval(pollBrain, 5000); }
  if (name === "volscan") { pollVolscan(false); }
  if (name === "n500") { pollN500(false); }
  if (name === "structural" && !structData) { pollStruct(); }
  if (name === "fo" && !foData) { pollFo(false); }
}

/* ---------- wiring ---------- */
document.querySelectorAll(".tab").forEach(t => t.onclick = () => showTab(t.dataset.tab));
document.querySelectorAll("button.f[data-f]").forEach(btn => btn.onclick = () => {
  document.querySelectorAll("button.f[data-f]").forEach(b=>b.classList.remove("on"));
  btn.classList.add("on"); filter = btn.dataset.f; render();
});
document.getElementById("q").oninput = e => { query = e.target.value.toLowerCase().trim(); render(); };
document.querySelectorAll("#t th").forEach(th => th.onclick = () => {
  const k = th.dataset.k;
  if (sortK === k) sortDir *= -1; else { sortK = k; sortDir = (k==="symbol")?1:-1; }
  render();
});
document.getElementById("b").onclick = e => { const tr = e.target.closest("tr.row"); if (tr) expand(tr); };
document.getElementById("brainb").onclick = e => { const tr = e.target.closest("tr.row"); if (tr) expandBrain(tr); };

function kpiTile(v, l, cls){
  return `<div class="kpi ${cls||''}"><div class="v">${v}</div><div class="l">${l}</div></div>`;
}
async function loadKpis(){
  const el = document.getElementById("kpis"); if (!el) return;
  const t = [];
  t.push(kpiTile(META.n ?? "–", "universe"));
  t.push(kpiTile(META.accumulation ?? 0, "deliv&#8209;conf", "good"));
  try {
    const b = await (await fetch("/api/brain")).json();
    t.push(kpiTile(b.counts.FLAGGED || 0, "flagged", "warn"));
    t.push(kpiTile(b.counts.WATCHING || 0, "watching"));
  } catch(e) {}
  try {
    const s = await (await fetch("/api/structural")).json();
    t.push(kpiTile(s.operable ?? "–", "operable"));
  } catch(e) {}
  el.innerHTML = t.join("");
}
loadKpis();
render();
</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, body: bytes, ctype: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, path: str) -> None:
        """Serve a vendored asset from ./static (read-only, whitelisted types)."""
        import posixpath
        rel = posixpath.normpath(path[len("/static/"):])
        if rel.startswith("..") or rel.startswith("/") or ".." in rel.split("/"):
            self.send_error(403); return
        fp = STATIC_DIR / rel
        ctype = {".js": "application/javascript", ".css": "text/css",
                 ".map": "application/json"}.get(fp.suffix)
        if ctype is None or not fp.is_file():
            self.send_error(404); return
        body = fp.read_bytes()
        # vendored library is pinned/immutable -> cache hard; our own charts.js
        # changes across builds -> never cache (so edits show without hard-refresh)
        cache = ("public, max-age=86400, immutable"
                 if "lightweight-charts" in fp.name else "no-store, must-revalidate")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path.startswith("/static/"):
            self._send_static(parsed.path)
            return
        if parsed.path.startswith("/api/chart/"):
            qs = parse_qs(parsed.query)
            sym = qs.get("symbol", [qs.get("underlying", [""])[0]])[0].strip().upper()
            days = qs.get("days", [str(CHART_DEFAULT_DAYS)])[0]
            fn = _CHART_LOADERS.get(parsed.path.rsplit("/", 1)[-1])
            if fn is None:
                self.send_error(404); return
            self._send(json.dumps(fn(sym, days)).encode(), "application/json")
            return
        if parsed.path == "/api/candles":
            sym = parse_qs(parsed.query).get("symbol", [""])[0].strip().upper()
            self._send(json.dumps(load_candles(sym)).encode(), "application/json")
            return
        if parsed.path == "/api/live":
            self._send(json.dumps(load_live()).encode(), "application/json")
            return
        if parsed.path == "/api/brain":
            self._send(json.dumps(load_brain()).encode(), "application/json")
            return
        if parsed.path == "/api/volscan":
            import volume_scan
            refresh = parse_qs(parsed.query).get("refresh", ["0"])[0] == "1"
            data = volume_scan.run_scan() if refresh else volume_scan.load_results()
            self._send(json.dumps(data).encode(), "application/json")
            return
        if parsed.path == "/api/n500":
            refresh = parse_qs(parsed.query).get("refresh", ["0"])[0] == "1"
            self._send(json.dumps(load_n500(refresh)).encode(), "application/json")
            return
        if parsed.path == "/api/structural":
            self._send(json.dumps(load_structural()).encode(), "application/json")
            return
        if parsed.path == "/api/fo":
            refresh = parse_qs(parsed.query).get("refresh", ["0"])[0] == "1"
            self._send(json.dumps(load_fo(refresh)).encode(), "application/json")
            return
        if parsed.path == "/api/fo_detail":
            ul = parse_qs(parsed.query).get("underlying", [""])[0].strip().upper()
            self._send(json.dumps(load_fo_detail(ul)).encode(), "application/json")
            return
        if parsed.path == "/api/structural_detail":
            sym = parse_qs(parsed.query).get("symbol", [""])[0].strip().upper()
            self._send(json.dumps(load_structural_detail(sym)).encode(), "application/json")
            return
        if parsed.path == "/api/transitions":
            sym = parse_qs(parsed.query).get("symbol", [""])[0].strip().upper()
            self._send(json.dumps(load_transitions(sym)).encode(), "application/json")
            return
        if parsed.path in ("/", "/index.html"):
            rows, meta = load_rows()
            html = (PAGE.replace("__DATA__", json.dumps(rows))
                        .replace("__META__", json.dumps(meta)))
            self._send(html.encode(), "text/html; charset=utf-8")
            return
        self.send_error(404)

    def log_message(self, *args) -> None:
        return


def main() -> None:
    p = argparse.ArgumentParser(description="Local accumulation-screen + live-depth dashboard.")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--host", default="127.0.0.1")
    args = p.parse_args()

    rows, meta = load_rows()
    db.init_db(db.connect())  # ensure ticks/alerts tables + temporal cols exist
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}"
    print(f"Screen: {meta['n']} names as of {meta['date']} "
          f"({meta['accumulation']} delivery-confirmed)")
    print(f"Dashboard live at  {url}   (Screen + Live tabs; Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")


if __name__ == "__main__":
    main()
