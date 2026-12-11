# Quant engine

The `quant/` package adds the parts AstraTrade was missing for real trading decisions: checked market data, a
Finviz-style screener, a set of trade setups ("plays"), position sizing tied to your account, a portfolio
backtester with realistic costs, and a scenario engine that simulates thousands of possible futures with five
different models. It sits beside the AI Council and feeds the existing approval flow. It never sends an order
by itself.

**Nothing here predicts the market.** Backtests and simulations describe what happened before and what the
models think is plausible. Real results are usually worse than a backtest. Treat every number as a rough
guide, not a promise.

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env          # then fill in your Alpaca paper keys (see "Keys" below)

python -m quant check AAPL                                  # where the data came from, and whether it looks right
python -m quant screen --preset oversold_uptrend            # today's matches
python -m quant plan NVDA --equity 10000                    # full plan: setup, stop, target, size, odds
python -m quant backtest --play rsi2_pullback --years 8 --equity 10000
python -m quant ladder --play rsi2_pullback --equity 10000 --max-dd 15 --target 12
python -m quant scenarios AAPL --days 63 --paths 20000
python -m quant size --equity 10000 --entry 180 --stop 172
```

Add `--json` for the full result. Add `--demo` to run on fake random-walk prices when you have no data
connection; every output is then stamped SYNTHETIC and means nothing about the market.

The same features are in the API under `/api/quant` (see "API" below).

## How the pieces fit

1. **Data** (`quant/data.py`). Daily bars come from Alpaca when your keys are set, otherwise Yahoo Finance.
   Prices are split and dividend adjusted. Every result carries its source, and quality checks flag gaps,
   bad bars and stale data. `check` compares Alpaca and Yahoo closes side by side. Fake prices are refused for
   real analysis.
2. **Screener** (`quant/screener.py`). Finviz-style rules on about 100 liquid stocks and ETFs, or your own
   list. Rules look like `rsi14="<30"`, `perf_3m="10..40"` or `close=above:sma200`. Seven presets are built in.
   With a Finviz Elite subscription you can pull their export instead.
3. **Plays** (`quant/plays.py`). Five fixed setups, each with an entry rule, an ATR-based stop, a profit target
   or exit rule, and a time limit: 20-day breakout, RSI(2) pullback, oversold bounce, 21-EMA pullback, and
   momentum near the 52-week high. All need at least $10M a day traded and a price above $5.
4. **Sizing** (`quant/sizing.py`). Risk a fixed share of the account on each trade (1% by default), then cap it
   by position size (20%), total open risk (6%), number of positions (8), cash on hand, trading volume, and a
   drawdown brake that halves size after a 10% drop and stops new trades after 20%. If the play's history
   shows no edge, fractional Kelly sizes it to zero.
5. **Backtester** (`quant/backtest.py`). Trades a play across many stocks with one shared account. Orders fill
   at the next day's open, never the signal day's close. Stops and targets that gap through fill at the open.
   It charges spread, a market-impact estimate, and SEC and FINRA fees. The last 40% of the period is kept as
   an out-of-sample test, and the result is compared with buying and holding SPY.
6. **Risk ladder** (`sizing.risk_ladder`). Resamples the backtest's trades thousands of times to show, for each
   risk level, the range of yearly returns, the bad-case drawdown and the chance of hitting your target. It
   suggests the highest risk level whose 95th-percentile drawdown stays within what you say you can stand.
   This is the "how much should I put in and what can I expect" answer.
7. **Scenarios** (`quant/scenarios.py`). Simulates thousands of price paths with five models: random walk
   (GBM), block bootstrap of real past returns, GARCH with fat tails, a two-regime calm/stressed model, and a
   jump model for crashes. Drift is pulled halfway toward a 7% a year prior, because past returns are a poor
   guide to future ones. Each model is scored on how well it would have forecast the last 16 periods, and the
   ensemble weights follow those scores. Output: median, likely range, 5–95% range, chance of a gain, chance of
   hitting the target before the stop, and the average loss in the worst 5% of paths.
8. **Trade plan** (`quant/trade_plan.py`). Puts it together for one stock: which plays trigger today, stop and
   target, the play's backtested edge, the simulated odds, the size for your account, real news, analyst,
   insider and congressional signals, and an earnings warning. The verdict is TAKE, CONSIDER, WATCH, PASS,
   NO_SETUP or DEMO_ONLY, with the reasons spelled out.

## Placing a trade

`POST /api/quant/plan` with `"create_pending_order": true` saves a bracket order (limit entry, take-profit and
stop-loss sent together) as a pending recommendation and returns a token. Nothing goes to the broker until you
call `POST /api/brokers/orders` with that token and `approve: true`, the same approval flow as before.

Orders go to **Alpaca paper trading** by default. Going live is your own decision and takes three deliberate
steps: set `ALPACA_PAPER=false`, set `ALPACA_LIVE_TRADING_ENABLED=true`, and send the confirm phrase
`I APPROVE` with each order. Run on paper for a good while first and compare the paper results with the
backtest.

## Keys and what each source costs

Put keys in `.env` in the project folder. `.env` is in `.gitignore`; never commit it and never paste keys into
chat or issues.

| Source | Used for | Key | Cost |
|---|---|---|---|
| Alpaca | prices, news (Benzinga), movers, orders | `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` from the paper dashboard | Free. IEX feed free; full-market SIP feed is a paid plan (`ALPACA_DATA_FEED=sip`) |
| Yahoo Finance (`yfinance`) | prices fallback, fundamentals, analyst targets, earnings, insider trades | none | Free, unofficial; can break or rate-limit |
| Financial Modeling Prep | Senate and House trade disclosures | `FMP_API_KEY` | Free tier is limited; paid plans for full access |
| Quiver Quantitative | congressional trades (alternative) | `QUIVER_API_KEY` | Paid |
| Finviz Elite | screener export | `FINVIZ_ELITE_TOKEN` | Paid subscription. The free site is not scraped |
| NewsAPI | news fallback | `NEWS_API_KEY` | Free developer tier |
| FRED | macro data | `FRED_API_KEY` | Free |
| Alpha Vantage | fundamentals fallback | `ALPHA_VANTAGE_API_KEY` | Free tier |

House and Senate Stock Watcher no longer serve their data, so they were dropped. There is no public API for
"Microsoft" trading data; Yahoo covers what MSN Money shows.

Set `ALLOW_MOCK_DATA=false` (the new default in `.env.example`) so the AI Council drops placeholder signals
instead of mixing them in. With it on, every placeholder is marked `mock` and given very low weight.

## API

All routes need a login except `/catalog`.

| Route | What it does |
|---|---|
| `GET /api/quant/catalog` | presets, plays, models, default universe |
| `GET /api/quant/data-check/{symbol}` | data source, quality warnings, Alpaca vs Yahoo check |
| `POST /api/quant/screen` | preset or custom filters |
| `POST /api/quant/size` | position size for one trade |
| `POST /api/quant/backtest` | portfolio backtest of a play |
| `POST /api/quant/risk-ladder` | returns and drawdowns by risk level |
| `POST /api/quant/scenarios` | multi-model simulation for one stock |
| `POST /api/quant/scenarios/portfolio` | joint simulation for a set of weights |
| `POST /api/quant/plan` | full trade plan, optional pending bracket order |

Without real data these routes answer 503 rather than analysing fake prices.

## Known limits

- The stock list is today's, so companies that collapsed are missing. Backtests look better than reality
  because of it.
- The plays are well-known public setups. Any edge they had may already be traded away.
- Daily bars only. Intraday stops can fill worse than modelled in fast markets.
- Yahoo is unofficial and can change without notice. Use Alpaca data for anything you act on.
- Congressional trades are disclosed up to 45 days late; the signal is weak and slow.
- Taxes are not modelled.
