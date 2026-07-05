# MVP_BRIEF.md — Hand this to Claude Code

Build the NSE accumulation/manipulation screener described in CLAUDE.md.
Read CLAUDE.md first. Build in the phase order below. Stop after each phase
so I can run and verify before continuing.

## Target structure
```
manipulation-scanner/
├── .env.example           # KITE_API_KEY, KITE_API_SECRET (no real secrets)
├── requirements.txt
├── config.py              # universe list, thresholds, paths
├── auth.py                # Kite login + token cache + clean re-login
├── data/
│   ├── universe.py        # NSE small/mid-cap instrument tokens
│   ├── bhavcopy.py        # EOD OHLCV + delivery % from NSE bhavcopy
│   └── historical.py      # Kite historical candles (rate-limited, 3 req/s)
├── scanner/
│   ├── signals.py         # volume_z, delivery_jump, pv_divergence
│   └── rank.py            # composite EOD score → daily watchlist
├── live/
│   ├── ticker.py          # KiteTicker, subscribe watchlist in full mode
│   ├── obi.py             # order-book imbalance + bidder_div per tick
│   └── alerts.py          # composite threshold → log + notify
├── store/
│   └── db.py              # SQLite schema: candles, scores, ticks, alerts
└── main.py                # orchestrate: EOD scan → watchlist → live stream
```

## Phase 1 — Data layer + auth (build & stop)
- `auth.py`: request-token → access-token flow, cache token to disk with date,
  auto-detect expiry, prompt re-login cleanly. This is the #1 pain point — get
  it solid.
- `bhavcopy.py`: download NSE sec_bhavdata for a date, return DataFrame with
  symbol, OHLCV, deliverable qty, delivery %. Handle weekends/holidays.
- `historical.py`: Kite candles with a hard 3 req/sec rate limiter.
- `db.py`: SQLite schema + insert/query helpers.
- Deliverable: I can pull one day of EOD data + delivery % and store it.

## Phase 2 — EOD scanner (build & stop)
- `signals.py`: the three EOD signals as pure DataFrame→Series functions + unit
  tests with synthetic data.
- `rank.py`: composite score, rank universe, write top 20–50 to watchlist table.
- Deliverable: run the scanner on N days of history, get a ranked watchlist.

## Phase 3 — Live depth monitor (build & stop)
- `ticker.py`: KiteTicker, subscribe watchlist tokens in `full` mode, parse
  5-level depth (qty + order count per level).
- `obi.py`: live OBI and bidder_div (bid order-count vs ask order-count).
- `alerts.py`: composite live score, threshold alerts, log every tick to SQLite.
- Deliverable: live console showing OBI + bidder divergence for the watchlist,
  alerts on threshold crossings.

## Phase 4 — Backtest harness (build & stop)
- Pull a few SEBI manipulation-order tickers (I'll supply), replay EOD signals,
  check whether the scanner would have flagged them pre-run-up.

## Rules
- Secrets only via .env. Never hardcode keys.
- No order-placement / trading code anywhere. Detection only.
- Throttle every Kite historical call. Cache where sensible.
- Type hints + docstrings. Signal functions must be pure and unit-tested.
