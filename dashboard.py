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
RECENT_TICK_WINDOW_S = 300  # live view shows only ticks within 5 min of the newest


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


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Accumulation Screen + Live Depth</title>
<style>
  :root { color-scheme: dark; }
  body { margin:0; background:#0d1117; color:#c9d1d9;
         font:14px/1.5 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif; }
  header { padding:16px 22px 0; }
  h1 { margin:0 0 4px; font-size:18px; }
  .sub { color:#8b949e; font-size:13px; }
  .warn { color:#d29922; }
  .tabs { display:flex; gap:6px; padding:10px 22px 0; }
  .tab { background:#161b22; color:#c9d1d9; border:1px solid #30363d; border-bottom:none;
         padding:8px 16px; border-radius:8px 8px 0 0; cursor:pointer; }
  .tab.on { background:#1f6feb; border-color:#1f6feb; color:#fff; }
  .bar { padding:12px 22px; display:flex; gap:8px; flex-wrap:wrap; align-items:center;
         border-top:1px solid #21262d; border-bottom:1px solid #21262d;
         position:sticky; top:0; background:#0d1117; z-index:5; }
  button.f { background:#161b22; color:#c9d1d9; border:1px solid #30363d;
             padding:6px 12px; border-radius:6px; cursor:pointer; }
  button.f.on { background:#1f6feb; border-color:#1f6feb; color:#fff; }
  input { background:#161b22; color:#c9d1d9; border:1px solid #30363d;
          padding:6px 10px; border-radius:6px; min-width:160px; }
  .pill { padding:2px 8px; border-radius:10px; font-size:12px; white-space:nowrap; }
  .accumulation { background:#163a23; color:#3fb950; }
  .churn { background:#3a1d1d; color:#f85149; }
  .other { background:#21262d; color:#8b949e; }
  .flag { background:#3a2a12; color:#e3b341; margin-left:4px; }
  table { border-collapse:collapse; width:100%; }
  th,td { padding:8px 14px; text-align:right; border-bottom:1px solid #161b22; }
  th:nth-child(2),td:nth-child(2){ text-align:left; }
  th { cursor:pointer; color:#8b949e; font-weight:600; user-select:none; }
  tr.row:hover { background:#11161d; cursor:pointer; }
  .pos { color:#3fb950; } .neg { color:#f85149; } .mut { color:#6e7681; }
  .detail td { background:#0a0d12; }
  .charts { display:flex; gap:26px; flex-wrap:wrap; padding:8px 4px; }
  .chart .lbl { color:#8b949e; font-size:12px; margin-bottom:2px; }
  .foot { padding:14px 22px; color:#6e7681; font-size:12px; }
  #live, #brain { display:none; }
  th:nth-child(2) ~ th { text-align:right; }
  .st { padding:2px 9px; border-radius:10px; font-size:12px; font-weight:600; }
  .st-FLAGGED { background:#3a2a12; color:#e3b341; }
  .st-WATCHING { background:#16263a; color:#58a6ff; }
  .st-CANDIDATE { background:#21262d; color:#8b949e; }
  .st-COOLING { background:#2a1d10; color:#d29922; }
  .st-EXPIRED { background:#1a1a1a; color:#6e7681; }
  .cbar { height:8px; background:#21262d; border-radius:5px; width:90px; display:inline-block; vertical-align:middle; overflow:hidden; }
  .cbar > i { display:block; height:100%; background:#3fb950; }
  .ev { font-size:12px; color:#8b949e; text-align:left !important; }
  .ev b { color:#c9d1d9; }
  .trow td { background:#0a0d12; font-size:12px; }
  .tr-line { color:#8b949e; padding:2px 0; }
  .livehead { padding:12px 22px; display:flex; gap:16px; align-items:center; flex-wrap:wrap; }
  .dot { width:9px; height:9px; border-radius:50%; background:#3fb950; display:inline-block; }
  .feed { padding:0 22px 18px; }
  .alert { border:1px solid #30363d; border-left:3px solid #d29922; border-radius:6px;
           padding:8px 12px; margin:8px 0; background:#11161d; }
  .alert .t { color:#6e7681; font-size:12px; }
  .alert.spoof { border-left-color:#f85149; }
  tr.hot td { background:#1a0f0f; }
</style></head>
<body>
<header>
  <h1>NSE Mid/Small-Cap Accumulation Screen</h1>
  <div class="sub warn">A screen — "unusual accumulation worth watching", never "manipulation" and never "buy". Weights/threshold are untuned placeholders.</div>
</header>
<div class="tabs">
  <div class="tab on" data-tab="screen">Screen (EOD)</div>
  <div class="tab" data-tab="live">Live depth</div>
  <div class="tab" data-tab="brain">Brain</div>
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

<script>
const DATA = __DATA__;
const META = __META__;
let filter = "all", sortK = "composite", sortDir = -1, query = "", liveTimer = null, brainTimer = null;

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
  det.innerHTML = `<td colspan="7"><div class="charts">
    <div class="chart"><div class="lbl">close (last ${c.length}) — ${last.close ?? ""}</div>${spark(c.map(x=>x.close),"#58a6ff")}</div>
    <div class="chart"><div class="lbl">volume — ${last.volume?.toLocaleString?.() ?? ""}</div>${spark(c.map(x=>x.volume),"#bc8cff")}</div>
    <div class="chart"><div class="lbl">delivery % — ${last.delivery_pct ?? ""}</div>${spark(c.map(x=>x.delivery_pct),"#3fb950")}</div>
  </div></td>`;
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
  det.innerHTML = `<td colspan="7">` + (h.length ? h.map(t =>
    `<div class="tr-line">${new Date(t.ts*1000).toLocaleString()} &nbsp; `
    + `${t.from_state ?? "UNIVERSE"} → <b>${t.to_state}</b> `
    + `(conf ${t.confidence==null?"–":(+t.confidence).toFixed(2)}) — ${t.reason ?? ""}</div>`).join("")
    : "no transitions") + `</td>`;
}
async function pollBrain() {
  let d;
  try { d = await (await fetch("/api/brain")).json(); } catch(e) { return; }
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

function showTab(name) {
  for (const id of ["screen","live","brain"])
    document.getElementById(id).style.display = name===id ? "" : "none";
  document.querySelectorAll(".tab").forEach(t => t.classList.toggle("on", t.dataset.tab===name));
  if (liveTimer) { clearInterval(liveTimer); liveTimer = null; }
  if (brainTimer) { clearInterval(brainTimer); brainTimer = null; }
  if (name === "live") { pollLive(); liveTimer = setInterval(pollLive, 3000); }
  if (name === "brain") { pollBrain(); brainTimer = setInterval(pollBrain, 5000); }
}

/* ---------- wiring ---------- */
document.querySelectorAll(".tab").forEach(t => t.onclick = () => showTab(t.dataset.tab));
document.querySelectorAll("button.f").forEach(btn => btn.onclick = () => {
  document.querySelectorAll("button.f").forEach(b=>b.classList.remove("on"));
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

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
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
