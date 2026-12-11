"""Portfolio backtester built to avoid the usual ways backtests lie.

* Signals are computed at a bar's close and filled at the NEXT bar's open (no same-bar look-ahead).
* Stops and targets are checked against each bar's high and low. If the bar opens through the stop, the fill is the
  open (gap risk). If both stop and target fall inside one bar, the stop is assumed to hit first.
* Costs: half the bid-ask spread, square-root market impact scaled by the stock's volatility and the order's share of
  daily dollar volume, extra slippage on stop fills, SEC and FINRA fees on sells. Commission is $0 by default (Alpaca).
* Whole shares, a cash check at fill time, one position per symbol, and sizing through :mod:`quant.sizing`.
* Split- and dividend-adjusted prices. Synthetic data is refused unless explicitly allowed, and labelled if used.
* Results are reported in-sample and out-of-sample (the most recent part of the period) and against buy-and-hold SPY,
  with a bootstrap confidence interval on the average trade.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pandas as pd

from simulation.metrics import performance_metrics

from .data import DataUnavailable, load_bars
from .indicators import enrich
from .plays import get_play
from .sizing import RiskConfig, position_size

LABEL = "BACKTEST: simulated on historical data. Past results do not guarantee future returns."


@dataclass
class CostModel:
    commission_per_share: float = 0.0
    half_spread_bps: float = 2.0
    impact_coef: float = 1.0
    stop_extra_slippage_bps: float = 5.0
    sec_fee_per_million: float = 27.80   # SEC Section 31 fee on sell proceeds; the rate changes, check sec.gov
    taf_per_share: float = 0.000166      # FINRA trading activity fee on sells
    taf_max: float = 8.30

    def slip_frac(self, order_value: float, adv: float, daily_vol: float, stop: bool = False) -> float:
        participation = order_value / adv if adv and adv > 0 else 0.0
        impact = self.impact_coef * (daily_vol if np.isfinite(daily_vol) else 0.02) * math.sqrt(max(participation, 0.0))
        return self.half_spread_bps / 1e4 + impact + (self.stop_extra_slippage_bps / 1e4 if stop else 0.0)

    def fees(self, side: str, shares: float, price: float) -> float:
        fee = self.commission_per_share * shares
        if side == "sell":
            fee += shares * price * self.sec_fee_per_million / 1e6 + min(self.taf_per_share * shares, self.taf_max)
        return fee


def _trade_stats(trades: list[dict[str, Any]], years: float, seed: int = 11) -> dict[str, Any]:
    closed = [t for t in trades if t.get("exit_date")]
    if not closed:
        return {"trades": 0}
    r = np.array([t["r_multiple"] for t in closed])
    pnl = np.array([t["pnl"] for t in closed])
    wins, losses = r[r > 0], r[r <= 0]
    gross_win, gross_loss = pnl[pnl > 0].sum(), -pnl[pnl <= 0].sum()
    rng = np.random.default_rng(seed)
    boots = rng.choice(r, size=(4000, len(r)), replace=True).mean(axis=1) if len(r) >= 5 else np.array([r.mean()])
    return {
        "trades": len(closed), "win_rate": round(float((r > 0).mean()), 4),
        "avg_win_r": round(float(wins.mean()), 3) if len(wins) else 0.0,
        "avg_loss_r": round(float(losses.mean()), 3) if len(losses) else 0.0,
        "payoff_ratio": round(float(wins.mean() / -losses.mean()), 3) if len(wins) and len(losses) and losses.mean() < 0 else None,
        "expectancy_r": round(float(r.mean()), 4),
        "expectancy_r_95ci": [round(float(np.percentile(boots, 2.5)), 4), round(float(np.percentile(boots, 97.5)), 4)],
        "prob_edge_positive": round(float((boots > 0).mean()), 3),
        "profit_factor": round(float(gross_win / gross_loss), 3) if gross_loss > 0 else None,
        "avg_bars_held": round(float(np.mean([t["bars_held"] for t in closed])), 1),
        "trades_per_year": round(len(closed) / years, 1) if years > 0 else None,
        "exit_reasons": pd.Series([t["exit_reason"] for t in closed]).value_counts().to_dict(),
    }


def run_backtest(symbols: list[str], play_key: str, years: float = 5.0, initial_equity: float = 10_000.0,
                 risk: RiskConfig | None = None, costs: CostModel | None = None, oos_fraction: float = 0.4,
                 allow_synthetic: bool = False, benchmark: str = "SPY") -> dict[str, Any]:
    risk = risk or RiskConfig()
    costs = costs or CostModel()
    play = get_play(play_key)
    n_days = int(years * 252)
    frames: dict[str, pd.DataFrame] = {}
    provenance, skipped = [], []
    for s in dict.fromkeys(x.upper() for x in symbols):
        try:
            bs = load_bars(s, n_days + 300, allow_synthetic=allow_synthetic)
        except DataUnavailable as exc:
            skipped.append({"symbol": s, "reason": str(exc)})
            continue
        e = enrich(bs.df)
        e["entry_sig"] = play.entry(e).fillna(False).astype(bool)
        e["exit_sig"] = play.exit_rule(e).fillna(False).astype(bool) if play.exit_rule else False
        e["daily_vol"] = e["close"].pct_change().rolling(20).std()
        frames[s] = e.set_index("date")
        provenance.append(bs.provenance())
    if not frames:
        raise DataUnavailable("No symbol had usable data. " + "; ".join(x["reason"] for x in skipped[:3]))

    all_dates = sorted(set().union(*[f.index for f in frames.values()]))
    dates = all_dates[-n_days:]
    cash, peak = float(initial_equity), float(initial_equity)
    positions: dict[str, dict[str, Any]] = {}
    pending_entries: list[dict[str, Any]] = []
    pending_exits: dict[str, str] = {}
    trades: list[dict[str, Any]] = []
    equity_curve, exposure = [], []
    last_close: dict[str, float] = {}

    def close_trade(sym: str, px: float, date: Any, reason: str, row: pd.Series, stop_fill: bool = False) -> None:
        nonlocal cash
        p = positions.pop(sym)
        fill = px * (1 - costs.slip_frac(p["shares"] * px, row["avg_dollar_vol20"], row["daily_vol"], stop_fill))
        fee = costs.fees("sell", p["shares"], fill)
        cash += p["shares"] * fill - fee
        pnl = (fill - p["entry_price"]) * p["shares"] - fee - p["entry_fee"]
        trades.append({"symbol": sym, "entry_date": str(p["entry_date"].date()), "entry_price": round(p["entry_price"], 4),
                       "exit_date": str(pd.Timestamp(date).date()), "exit_price": round(fill, 4), "shares": p["shares"],
                       "pnl": round(pnl, 2), "r_multiple": round(pnl / p["initial_risk"], 3) if p["initial_risk"] > 0 else 0.0,
                       "exit_reason": reason, "bars_held": p["bars_held"]})

    for i, date in enumerate(dates):
        bars = {s: f.loc[date] for s, f in frames.items() if date in f.index}
        # 1) next-open executions decided at the previous close
        for sym, reason in list(pending_exits.items()):
            if sym in positions and sym in bars:
                close_trade(sym, float(bars[sym]["open"]), date, reason, bars[sym])
                pending_exits.pop(sym)
        for order in pending_entries:
            sym = order["symbol"]
            if sym in positions or sym not in bars:
                continue
            row = bars[sym]
            fill = float(row["open"]) * (1 + costs.slip_frac(order["shares"] * float(row["open"]), row["avg_dollar_vol20"], row["daily_vol"]))
            shares = order["shares"]
            if shares * fill + costs.fees("buy", shares, fill) > cash:
                shares = math.floor(cash / (fill * 1.001)) if not risk.fractional_shares else cash / (fill * 1.001)
            if shares <= 0:
                continue
            fee = costs.fees("buy", shares, fill)
            cash -= shares * fill + fee
            stop = fill - order["stop_dist"]
            positions[sym] = {"shares": shares, "entry_price": fill, "entry_date": pd.Timestamp(date), "stop": stop,
                              "target": play.target_price(fill, stop), "initial_risk": shares * order["stop_dist"],
                              "entry_fee": fee, "bars_held": 0}
        pending_entries = []
        # 2) intrabar stop / target
        for sym in list(positions):
            if sym not in bars:
                continue
            row, p = bars[sym], positions[sym]
            o, h, lo = float(row["open"]), float(row["high"]), float(row["low"])
            entered_today = p["entry_date"] == pd.Timestamp(date)
            if not entered_today and o <= p["stop"]:
                close_trade(sym, o, date, "stop_gap", row, True)
            elif lo <= p["stop"]:
                close_trade(sym, p["stop"], date, "stop", row, True)
            elif p["target"] is not None and not entered_today and o >= p["target"]:
                close_trade(sym, o, date, "target_gap", row)
            elif p["target"] is not None and h >= p["target"]:
                close_trade(sym, p["target"], date, "target", row)
        # 3) mark to market
        for s, row in bars.items():
            last_close[s] = float(row["close"])
        invested = sum(p["shares"] * last_close.get(s, p["entry_price"]) for s, p in positions.items())
        equity = cash + invested
        peak = max(peak, equity)
        equity_curve.append((date, equity))
        exposure.append(invested / equity if equity > 0 else 0.0)
        if i == len(dates) - 1:
            break
        # 4) decisions at the close, executed next open
        for sym, p in positions.items():
            if sym not in bars:
                continue
            p["bars_held"] += 1
            if bool(bars[sym]["exit_sig"]):
                pending_exits[sym] = "exit_rule"
            elif p["bars_held"] >= play.max_hold:
                pending_exits[sym] = "time"
        slots = risk.max_positions - len(positions)
        if slots <= 0:
            continue
        cands = [(s, r) for s, r in bars.items() if s not in positions and bool(r["entry_sig"]) and np.isfinite(r["atr14"])]
        cands.sort(key=lambda x: (x[1].get(play.rank, 0) if pd.notna(x[1].get(play.rank)) else 0), reverse=not play.rank_ascending)
        open_risk = sum(max(0.0, last_close.get(s, p["entry_price"]) - p["stop"]) * p["shares"] for s, p in positions.items())
        cash_left = cash
        for sym, row in cands[:slots]:
            px, stop_dist = float(row["close"]), play.stop_atr * float(row["atr14"])
            sz = position_size(equity, px, px - stop_dist, risk, cash=cash_left, open_risk_pct=open_risk / equity * 100,
                               current_drawdown_pct=(1 - equity / peak) * 100, avg_dollar_volume=float(row["avg_dollar_vol20"]))
            if sz["shares"] > 0:
                pending_entries.append({"symbol": sym, "shares": sz["shares"], "stop_dist": stop_dist})
                cash_left -= sz["position_value"]
                open_risk += sz["dollars_at_risk"]

    for sym in list(positions):  # mark open positions to the last close as an exit, flagged
        f = frames[sym]
        row = f.loc[f.index[f.index <= dates[-1]][-1]]
        close_trade(sym, float(row["close"]), dates[-1], "open_at_end", row)

    eq = pd.Series([v for _, v in equity_curve], index=pd.DatetimeIndex([d for d, _ in equity_curve]))
    years_run = len(eq) / 252
    split = eq.index[int(len(eq) * (1 - oos_fraction))] if 0 < oos_fraction < 1 else None

    def seg(lo: Any, hi: Any) -> dict[str, Any]:
        part = eq[(eq.index >= lo) & (eq.index <= hi)] if lo is not None else eq
        tr = [t for t in trades if lo is None or (pd.Timestamp(t["entry_date"]) >= lo and pd.Timestamp(t["entry_date"]) <= hi)]
        return {"start": str(part.index[0].date()), "end": str(part.index[-1].date()), "metrics": performance_metrics(part),
                "trade_stats": _trade_stats(tr, len(part) / 252)}

    bench = None
    try:
        bb = load_bars(benchmark, n_days + 20, allow_synthetic=allow_synthetic).df.set_index("date")["close"]
        bb = bb.reindex(eq.index).ffill().dropna()
        if len(bb) > 2:
            bench = {"symbol": benchmark, "metrics": performance_metrics(bb / bb.iloc[0] * initial_equity)}
    except DataUnavailable:
        pass

    yearly = eq.groupby(eq.index.year).agg(lambda s: s.iloc[-1] / s.iloc[0] - 1)
    synthetic = any(p["synthetic"] for p in provenance)
    caveats = [
        "Universe is today's stock list, so companies that collapsed or were delisted are missing (survivorship bias): real results are usually worse.",
        "Plays use fixed rules chosen before this test, but they are well-known setups; any rule picked because it looked good here is in-sample.",
        "Fills assume you can trade at the open with modelled slippage. Real fills in fast markets can be worse.",
    ]
    if synthetic:
        caveats.insert(0, "SYNTHETIC DATA: these numbers come from random-walk demo prices and say nothing about the real market.")
    return {
        "label": LABEL, "play": play.info(), "symbols": list(frames), "skipped": skipped, "initial_equity": initial_equity,
        "final_equity": round(float(eq.iloc[-1]), 2), "risk_config": risk.to_dict(), "cost_model": asdict(costs),
        "full_period": seg(None, None),
        "in_sample": seg(eq.index[0], split) if split is not None else None,
        "out_of_sample": seg(split, eq.index[-1]) if split is not None else None,
        "benchmark": bench, "avg_exposure": round(float(np.mean(exposure)), 3),
        "yearly_returns": {int(k): round(float(v), 4) for k, v in yearly.items()},
        "equity_curve": [{"date": str(d.date()), "equity": round(float(v), 2)} for d, v in eq.items()][:: max(1, len(eq) // 400)],
        "trades": trades, "trade_r": [t["r_multiple"] for t in trades], "years": round(years_run, 2),
        "data": provenance, "synthetic": synthetic, "caveats": caveats,
    }
