# CLAUDE.md — NSE Manipulation / Accumulation Scanner

## What this project is
A **screener** that flags NSE small/mid-cap stocks showing signs of early
accumulation or coordinated demand-creation (pump precursors), by combining
EOD signals with live order-book depth analysis.

It is a **screener, not a trading signal**. Output is "unusual accumulation
worth watching," never "manipulation confirmed" and never "buy." Do not add
order-placement code. Detection only.

## Stack
- Python 3.11+, VS Code + Claude Code
- Zerodha **Kite Connect (paid)** — REST + `KiteTicker` WebSocket
- SQLite for storage, pandas/numpy for signals, APScheduler for jobs

## CRITICAL Kite Connect facts (the model guesses these wrong — do not)
- Historical API gives OHLCV candles only. **No historical delivery %** and
  **no historical order-book depth.** Depth is live-only via WebSocket.
- Delivery % comes from **NSE bhavcopy (sec_bhavdata)**, NOT from Kite.
- `KiteTicker` `full` mode tick includes 5-level depth with **quantity AND
  order count per level**. Order count per level = our "number of bidders"
  signal. There is no per-order breakdown beyond the count.
- Access token **expires daily** (~6 AM IST). Must re-login each morning;
  cache the token, fail gracefully, prompt clean re-login.
- Historical API rate limit: **3 requests/sec**. Throttle every loop that
  hits it. This is mandatory, not optional.
- Don't stream the whole universe on the socket — stream only the daily
  watchlist (20–50 names).

## Architecture
EOD scanner ranks the universe → writes tomorrow's watchlist → next session
the live monitor streams depth for just those names → computes live signals →
alerts + logs everything to SQLite for backtesting.

## Signals
EOD:
- `volume_z`     : today vol vs 20-day trailing mean/std
- `delivery_jump`: delivery % vs trailing mean (rising = real accumulation)
- `pv_divergence`: volume up + price flat = accumulation flag
Live:
- `obi`          : (bid_qty − ask_qty)/(bid_qty + ask_qty) over 5 levels
- `bidder_div`   : bid order-count vs ask order-count divergence (CORE signal)
- `composite`    : weighted blend → suspicion score → alert threshold

## Guardrails
- Never commit API keys. All secrets via .env / python-dotenv.
- False positives are expected: index inclusion, results, genuine news and
  legit institutional buying all look like accumulation. Flag, don't conclude.
- Backtest against SEBI manipulation orders (labeled real cases) before trusting.

## Conventions
- Type hints everywhere; small pure functions for signals (easy to unit test).
- Every signal function takes a DataFrame and returns a Series, no side effects.
- Log to SQLite, not print, for anything you'd want to backtest later.
