/* charts.js — shared TradingView Lightweight Charts v5 module (CHARTS_MVP).
 *
 * Renders ONLY our stored data from our /api/chart/* endpoints. No analytics in
 * JS — the Python signal code computes everything; this file only draws. The
 * value-add is MARKERS: our evidence stamped on the exact bars.
 *
 * v5 conventions (verified against the shipped bundle, not v3/v4 memory):
 *   - series via chart.addSeries(SeriesDefinition, options, paneIndex)
 *   - markers via LightweightCharts.createSeriesMarkers(series, [...])
 *   - attributionLogo left ENABLED (Apache-2.0 attribution requirement)
 */
(function () {
  const LWC = window.LightweightCharts;
  if (!LWC) { console.error("[charts] Lightweight Charts not loaded"); return; }

  const MK = {
    VOL_SPIKE:        { shape: "arrowUp", position: "belowBar", color: "#f0b429", label: "vol" },
    STATE_TRANSITION: { shape: "circle",  position: "aboveBar", color: "#3987e5", label: "state" },
    BID_STACK:        { shape: "square",  position: "belowBar", color: "#ec835a", label: "bid" },
    CATALYST_NOTE:    { shape: "circle",  position: "aboveBar", color: "#b6b5aa", label: "news" },
  };
  const STATE_COLOR = { CANDIDATE: "#898781", WATCHING: "#f0b429", FLAGGED: "#ef5350",
                        COOLING: "#3987e5", EXPIRED: "#6f6e68" };

  async function j(u) { const r = await fetch(u); if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); }

  async function createSymbolChart(container, symbol, opts) {
    opts = Object.assign({ days: 250, height: 360, volume: true, delivery: true }, opts || {});
    container.innerHTML = "";
    container.style.position = "relative";

    // Explicit size — NOT autoSize. autoSize's ResizeObserver on a canvas inside
    // a table cell causes layout thrash / "stuck loading" and slows the whole page.
    const chart = LWC.createChart(container, {
      width: container.clientWidth || 640, height: opts.height,
      layout: { background: { color: "transparent" }, textColor: "#b6b5aa", attributionLogo: true,
                fontFamily: "system-ui, -apple-system, Segoe UI, sans-serif" },
      grid: { vertLines: { color: "rgba(255,255,255,.05)" }, horzLines: { color: "rgba(255,255,255,.05)" } },
      rightPriceScale: { borderColor: "rgba(255,255,255,.10)" },
      timeScale: { borderColor: "rgba(255,255,255,.10)", rightOffset: 3 },
      crosshair: { mode: LWC.CrosshairMode.Normal },
    });

    const candle = chart.addSeries(LWC.CandlestickSeries, {
      upColor: "#34d06a", downColor: "#ef5350", borderVisible: false,
      wickUpColor: "#34d06a", wickDownColor: "#ef5350",
    }, 0);

    const q = `symbol=${encodeURIComponent(symbol)}&days=${opts.days}`;
    const reqs = [j(`/api/chart/candles?${q}`), j(`/api/chart/markers?${q}`),
                  opts.volume ? j(`/api/chart/volume?${q}`) : Promise.resolve(null),
                  opts.delivery ? j(`/api/chart/delivery?${q}`) : Promise.resolve(null)];
    const [candles, markers, volume, delivery] = await Promise.all(reqs);

    if (!candles.length) {
      container.innerHTML = `<div class="sub" style="padding:10px">no candle data for ${symbol}</div>`;
      return null;
    }
    candle.setData(candles);

    let pane = 1;
    if (volume) {
      const vol = chart.addSeries(LWC.HistogramSeries, { priceFormat: { type: "volume" } }, pane++);
      vol.setData(volume);
    }
    if (delivery && delivery.length) {
      const dl = chart.addSeries(LWC.LineSeries, {
        color: "#3987e5", lineWidth: 2,
        priceFormat: { type: "custom", minMove: 0.1, formatter: (v) => v.toFixed(0) + "%" },
      }, pane++);
      dl.setData(delivery);
    }

    // optional filter (e.g. Brain chart shows only STATE_TRANSITION markers)
    const mkData = opts.markerTypes ? markers.filter((m) => opts.markerTypes.includes(m.type)) : markers;
    const mk = mkData.map((m) => {
      const cfg = MK[m.type] || MK.CATALYST_NOTE;
      const color = (m.type === "STATE_TRANSITION" && STATE_COLOR[m.to_state]) ? STATE_COLOR[m.to_state] : cfg.color;
      return { time: m.time, position: cfg.position, shape: cfg.shape, color, text: cfg.label, size: 1 };
    });
    if (mk.length) LWC.createSeriesMarkers(candle, mk);

    // hover tooltip: OHLC + full marker text at the crosshair bar
    const byTime = {};
    mkData.forEach((m) => { (byTime[m.time] = byTime[m.time] || []).push(m); });
    const tip = document.createElement("div");
    tip.className = "lwc-tip"; tip.style.display = "none";
    container.appendChild(tip);
    chart.subscribeCrosshairMove((p) => {
      if (!p.time || !p.point) { tip.style.display = "none"; return; }
      const b = p.seriesData.get(candle);
      let html = `<b>${p.time}</b>`;
      if (b) html += `<br>O ${b.open} · H ${b.high} · L ${b.low} · C ${b.close}`;
      const ms = byTime[p.time];
      if (ms) html += "<hr>" + ms.map((m) =>
        `<span class="lwc-mk lwc-${m.type}">${m.type.replace(/_/g, " ").toLowerCase()}</span> ${m.text}`).join("<br>");
      tip.innerHTML = html; tip.style.display = "block";
      const x = Math.min(p.point.x + 14, container.clientWidth - 244);
      tip.style.left = Math.max(6, x) + "px";
      tip.style.top = Math.max(6, p.point.y - 10) + "px";
    });

    if (opts.onMarkerClick) {
      chart.subscribeClick((p) => {
        if (!p.time) return;
        const ms = byTime[p.time];
        if (ms && ms.length) opts.onMarkerClick(ms, p.time);
      });
    }

    chart.timeScale().fitContent();
    return { chart, candle };
  }

  window.MMCharts = { createSymbolChart };
})();
