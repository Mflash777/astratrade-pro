"""Position sizing: how much to put into a trade given the account, the stop, and the evidence.

The core rule is fixed-fractional risk: decide what fraction of equity you are willing to lose if the
stop is hit (1% by default), then buy ``risk_dollars / (entry - stop)`` shares. That number is then cut
by every limit that applies, and the result says which limit was binding:

* max position size (% of equity),
* total open risk across positions ("portfolio heat"),
* cash on hand minus a reserve,
* liquidity: never more than a small share of the stock's average daily dollar volume,
* a drawdown throttle that halves risk after a 10% drawdown and stops new trades after 20%,
* fractional Kelly, when backtest statistics are supplied. A negative-edge setup gets zero shares.

:func:`risk_ladder` answers "what return can I expect, and how much should I risk per trade?" by
resampling a strategy's real backtest trades thousands of times at several risk levels.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np


@dataclass
class RiskConfig:
    risk_per_trade_pct: float = 1.0          # % of equity lost if the stop is hit
    max_position_pct: float = 20.0           # largest single position, % of equity
    max_portfolio_heat_pct: float = 6.0      # total open risk across positions, % of equity
    max_positions: int = 8
    kelly_fraction: float = 0.25             # use a quarter of full Kelly when edge stats are known
    min_cash_reserve_pct: float = 5.0
    max_adv_participation: float = 0.01      # at most 1% of 20-day average dollar volume
    drawdown_throttle: list[tuple[float, float]] = field(default_factory=lambda: [(10.0, 0.5), (20.0, 0.0)])
    fractional_shares: bool = False          # Alpaca bracket orders need whole shares

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def kelly_risk_fraction(win_rate: float, payoff_ratio: float) -> float:
    """Full-Kelly fraction of equity to *risk* per trade, where a loss costs 1R and a win pays ``payoff_ratio`` R."""
    if payoff_ratio <= 0:
        return 0.0
    return win_rate - (1 - win_rate) / payoff_ratio


def position_size(equity: float, entry: float, stop: float, cfg: RiskConfig | None = None, cash: float | None = None,
                  open_risk_pct: float = 0.0, current_drawdown_pct: float = 0.0, win_rate: float | None = None,
                  payoff_ratio: float | None = None, avg_dollar_volume: float | None = None,
                  side: str = "long") -> dict[str, Any]:
    cfg = cfg or RiskConfig()
    notes: list[str] = []
    if equity <= 0 or entry <= 0:
        return {"shares": 0, "reason": "equity and entry must be positive"}
    per_share_risk = (entry - stop) if side == "long" else (stop - entry)
    if per_share_risk <= 0:
        return {"shares": 0, "reason": "stop must be below entry for a long (above for a short)"}

    risk_pct = cfg.risk_per_trade_pct
    limits: dict[str, float] = {}
    kelly = None
    if win_rate is not None and payoff_ratio is not None:
        kelly = kelly_risk_fraction(win_rate, payoff_ratio)
        if kelly <= 0:
            return {"shares": 0, "reason": f"no edge: win rate {win_rate:.0%} with payoff {payoff_ratio:.2f}R has negative Kelly",
                    "kelly_full_pct": round(kelly * 100, 2)}
        k_pct = kelly * cfg.kelly_fraction * 100
        if k_pct < risk_pct:
            notes.append(f"fractional Kelly ({cfg.kelly_fraction:g}x) caps risk at {k_pct:.2f}%")
            risk_pct = k_pct
    passed = [mult for dd, mult in sorted(cfg.drawdown_throttle) if current_drawdown_pct >= dd]
    if passed and passed[-1] < 1:
        notes.append(f"account is {current_drawdown_pct:.1f}% below its peak: risk x{passed[-1]:g}")
        risk_pct *= passed[-1]
    heat_left = max(0.0, cfg.max_portfolio_heat_pct - open_risk_pct)
    if heat_left < risk_pct:
        notes.append(f"portfolio heat: only {heat_left:.2f}% risk budget left")
        risk_pct = heat_left
    risk_dollars = equity * risk_pct / 100

    limits["risk"] = risk_dollars / per_share_risk
    limits["max_position"] = equity * cfg.max_position_pct / 100 / entry
    if cash is not None:
        limits["cash"] = max(0.0, cash - equity * cfg.min_cash_reserve_pct / 100) / entry
    if avg_dollar_volume:
        limits["liquidity"] = avg_dollar_volume * cfg.max_adv_participation / entry
    binding = min(limits, key=lambda k: limits[k])
    raw = max(0.0, limits[binding])
    shares = round(raw, 4) if cfg.fractional_shares else float(math.floor(raw))
    value = shares * entry
    at_risk = shares * per_share_risk
    out: dict[str, Any] = {
        "shares": shares, "position_value": round(value, 2), "position_pct_of_equity": round(value / equity * 100, 2),
        "dollars_at_risk": round(at_risk, 2), "risk_pct_of_equity": round(at_risk / equity * 100, 3),
        "per_share_risk": round(per_share_risk, 4), "binding_limit": binding,
        "limits_shares": {k: round(v, 2) for k, v in limits.items()}, "notes": notes, "config": cfg.to_dict(),
    }
    if kelly is not None:
        out["kelly_full_pct"] = round(kelly * 100, 2)
    if win_rate is not None and payoff_ratio is not None:
        ev_r = win_rate * payoff_ratio - (1 - win_rate)
        out["expected_value_per_trade"] = round(ev_r * at_risk, 2)
        out["expected_r"] = round(ev_r, 3)
    if shares == 0:
        out["reason"] = f"limit '{binding}' leaves less than one share"
    return out


def risk_ladder(trade_r: list[float], trades_per_year: float, equity: float, max_drawdown_tolerance_pct: float = 20.0,
                target_return_pct: float | None = None, risk_levels: list[float] | None = None, years: float = 1.0,
                n_sims: int = 5000, seed: int = 7) -> dict[str, Any]:
    """Resample a strategy's real trade outcomes (in R multiples) to project a year of trading at each risk level.

    Returns, per risk level, the return and max-drawdown distribution, the chance of losing money, the chance of
    hitting ``target_return_pct``, and the recommended level: the highest risk whose 95th-percentile drawdown stays
    inside your tolerance.
    """
    r = np.asarray([x for x in trade_r if np.isfinite(x)], dtype=float)
    if len(r) < 20:
        return {"ok": False, "reason": f"only {len(r)} backtest trades: too few to project returns honestly (need 20+)"}
    rng = np.random.default_rng(seed)
    risk_levels = risk_levels or [0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0]
    n_trades = rng.poisson(max(trades_per_year * years, 1), size=n_sims)
    n_max = int(n_trades.max()) or 1
    draws = rng.choice(r, size=(n_sims, n_max), replace=True)
    mask = np.arange(n_max)[None, :] < n_trades[:, None]
    rows = []
    for risk in risk_levels:
        f = risk / 100
        growth = np.where(mask, np.clip(1 + f * draws, 1e-6, None), 1.0)
        path = np.cumprod(growth, axis=1)
        final = path[:, -1]
        peak = np.maximum.accumulate(np.concatenate([np.ones((n_sims, 1)), path], axis=1), axis=1)[:, 1:]
        mdd = ((path / peak) - 1).min(axis=1)
        ret = (final - 1) * 100
        row: dict[str, Any] = {"risk_per_trade_pct": risk,
               "return_pct": {p: round(float(np.percentile(ret, p)), 2) for p in (5, 25, 50, 75, 95)},
               "expected_return_pct": round(float(ret.mean()), 2),
               "max_drawdown_pct": {p: round(float(np.percentile(-mdd * 100, p)), 2) for p in (50, 95)},
               "prob_loss": round(float((ret < 0).mean()), 3),
               "prob_drawdown_over_tolerance": round(float((-mdd * 100 > max_drawdown_tolerance_pct).mean()), 3),
               "ending_equity_median": round(float(np.median(final) * equity), 2)}
        if target_return_pct is not None:
            row["prob_hit_target"] = round(float((ret >= target_return_pct).mean()), 3)
        rows.append(row)
    ok_rows = [x for x in rows if x["max_drawdown_pct"][95] <= max_drawdown_tolerance_pct]
    rec = max(ok_rows, key=lambda x: x["risk_per_trade_pct"]) if ok_rows else None
    exp_r = float(r.mean())
    return {"ok": True, "trades_sampled": int(len(r)), "trades_per_year": round(trades_per_year, 1),
            "mean_r": round(exp_r, 3), "win_rate": round(float((r > 0).mean()), 3), "simulations": n_sims,
            "ladder": rows, "recommended_risk_per_trade_pct": rec["risk_per_trade_pct"] if rec else None,
            "recommendation_reason": (f"highest risk level whose 95th-percentile drawdown stays under {max_drawdown_tolerance_pct}%"
                                      if rec else f"every level tested breaks your {max_drawdown_tolerance_pct}% drawdown limit"),
            "warning": None if exp_r > 0 else "average trade loses money in the backtest: no risk level makes this profitable"}
