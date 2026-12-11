"""Turn a symbol into a complete, checked trade plan: setup, stop, target, evidence, scenarios and size.

The plan answers four questions before any order exists:

1. Is a setup actually triggering today, on clean, current data?
2. Has this setup made money historically, after costs, out of sample? (portfolio backtest across liquid stocks)
3. What do thousands of simulated paths say about hitting the target before the stop? (scenario ensemble)
4. Given *your* account, open risk and drawdown, how many shares? (position sizing)

The resulting order is a suggestion. It goes to the broker only through the approval flow.
"""

from __future__ import annotations

import time
from typing import Any

import pandas as pd

from .backtest import run_backtest
from .data import load_bars
from .indicators import enrich
from .plays import PLAYS, get_play
from .scenarios import run_scenarios
from .screener import DEFAULT_UNIVERSE
from .sizing import RiskConfig, position_size

STATS_UNIVERSE = DEFAULT_UNIVERSE[:40]
_STATS_CACHE: dict[tuple[str, bool], tuple[float, dict[str, Any]]] = {}


def play_edge(play_key: str, allow_synthetic: bool = False, years: float = 6.0) -> dict[str, Any]:
    """Historical edge of a play across a broad liquid universe (cached for 12 hours)."""
    key = (play_key, allow_synthetic)
    hit = _STATS_CACHE.get(key)
    if hit and time.time() - hit[0] < 43_200:
        return hit[1]
    bt = run_backtest(STATS_UNIVERSE, play_key, years=years, initial_equity=100_000, allow_synthetic=allow_synthetic,
                      risk=RiskConfig(max_positions=10))
    out = {"full": bt["full_period"]["trade_stats"], "out_of_sample": bt["out_of_sample"]["trade_stats"] if bt["out_of_sample"] else None,
           "cagr": bt["full_period"]["metrics"]["cagr"], "max_drawdown": bt["full_period"]["metrics"]["max_drawdown"],
           "benchmark": bt["benchmark"], "trade_r": bt["trade_r"], "years": bt["years"], "synthetic": bt["synthetic"],
           "universe_size": len(bt["symbols"])}
    _STATS_CACHE[key] = (time.time(), out)
    return out


def edge_stats(edge: dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    """Prefer out-of-sample stats; fall back to the full period when the out-of-sample sample is too small."""
    if not edge:
        return {}, "none"
    oos = edge.get("out_of_sample") or {}
    if oos.get("trades", 0) >= 20:
        return oos, "out-of-sample"
    return edge.get("full") or {}, "full-period"


def triggered_plays(e: pd.DataFrame) -> list[str]:
    return [k for k, p in PLAYS.items() if bool(p.entry(e).fillna(False).iloc[-1])]


def build_plan(symbol: str, play_key: str | None = None, equity: float = 10_000.0, cash: float | None = None,
               risk: RiskConfig | None = None, open_risk_pct: float = 0.0, drawdown_pct: float = 0.0,
               n_paths: int = 5000, with_edge: bool = True, with_signals: bool = True,
               allow_synthetic: bool = False) -> dict[str, Any]:
    risk = risk or RiskConfig()
    symbol = symbol.upper()
    bs = load_bars(symbol, 800, allow_synthetic=allow_synthetic)
    e = enrich(bs.df)
    last = e.iloc[-1]
    active = triggered_plays(e)
    key = play_key or (active[0] if active else None)
    reasons: list[str] = []
    warnings = list(bs.warnings)
    plan: dict[str, Any] = {"symbol": symbol, "as_of": bs.as_of, "price": round(float(last["close"]), 2), "data": bs.provenance(),
                            "plays_triggered_today": active, "synthetic": bs.synthetic}
    if key is None:
        plan.update({"verdict": "NO_SETUP", "reasons": ["None of the plays trigger on the latest bar."], "warnings": warnings})
        return plan
    play = get_play(key)
    if key not in active:
        reasons.append(f"'{play.label}' is NOT triggering today; plan shown for reference only.")
    entry = float(last["close"])
    atr = float(last["atr14"])
    stop = play.stop_price(entry, atr)
    target = play.target_price(entry, stop)
    plan.update({"play": play.info(), "entry_reference": round(entry, 2), "stop": round(stop, 2),
                 "target": round(target, 2) if target else None, "atr14": round(atr, 3),
                 "risk_per_share": round(entry - stop, 3), "reward_risk": play.target_r})

    edge = play_edge(key, allow_synthetic) if with_edge else None
    win_rate = payoff = None
    if edge:
        st, basis = edge_stats(edge)
        plan["historical_edge"] = {**{k: v for k, v in edge.items() if k != "trade_r"}, "basis": basis}
        if st.get("trades", 0) >= 20 and st.get("payoff_ratio"):
            win_rate, payoff = st["win_rate"], st["payoff_ratio"]
            lab = basis.capitalize()
            if st["expectancy_r_95ci"][0] > 0:
                reasons.append(f"{lab} average trade +{st['expectancy_r']:.2f}R over {st['trades']} trades; 95% interval stays above zero.")
            elif st["expectancy_r"] > 0:
                reasons.append(f"{lab} average trade +{st['expectancy_r']:.2f}R over {st['trades']} trades, but the 95% interval includes zero.")
            else:
                reasons.append(f"{lab} average trade {st['expectancy_r']:.2f}R over {st['trades']} trades: this setup has not made money.")
        else:
            reasons.append("Too few historical trades to trust the edge estimate.")

    horizon = min(play.max_hold, 63)
    sc = run_scenarios(symbol, horizon, n_paths, stop=stop, target=target, allow_synthetic=allow_synthetic, do_calibrate=False)
    ens = sc["ensemble"]
    plan["scenarios"] = {"horizon_days": horizon, "total_paths": sc["total_paths"], "return_pct": ens["return_pct"],
                         "prob_up": ens["prob_up"], "prob_target_before_stop": ens.get("prob_target_before_stop"),
                         "prob_stop_before_target": ens.get("prob_stop_before_target"),
                         "model_disagreement_pct": sc["model_disagreement_pct"]}
    if target and ens.get("prob_target_before_stop") is not None:
        need = 1 / (1 + play.target_r) if play.target_r else None
        p = ens["prob_target_before_stop"]
        if need:
            reasons.append(f"Simulations: {p:.0%} chance to reach the target before the stop within {horizon} days "
                           f"(break-even at {play.target_r:g}R is {need:.0%}).")

    sizing = position_size(equity, entry, stop, risk, cash=cash, open_risk_pct=open_risk_pct, current_drawdown_pct=drawdown_pct,
                           win_rate=win_rate, payoff_ratio=payoff, avg_dollar_volume=float(last["avg_dollar_vol20"]))
    plan["sizing"] = sizing

    if with_signals:
        try:
            from data_sources.aggregator import IntelligenceAggregator, is_mock
            from data_sources.base import signal_summary
            sigs = IntelligenceAggregator().collect(symbol)
            real = [s for s in sigs if not is_mock(s)]
            plan["signals"] = {"summary_real_only": signal_summary(real), "real_count": len(real), "mock_count": len(sigs) - len(real),
                               "headlines": next((s.details.get("headlines", [])[:5] for s in real if s.source == "news"), []),
                               "congress": next(({k: v for k, v in s.details.items() if k != "trades"} for s in real
                                                 if s.source == "congress_trading"), None),
                               "analysts": next((s.details for s in real if s.source == "analyst"), None)}
            from data_sources.yahoo_extras import insider_trades
            plan["signals"]["insider_trades"] = (insider_trades(symbol, 10) or [])
        except Exception as exc:  # noqa: BLE001
            plan["signals"] = {"error": str(exc)}
        try:
            from data_sources.yahoo_extras import next_earnings_date
            ned = next_earnings_date(symbol)
            if ned:
                days = (pd.Timestamp(ned) - pd.Timestamp(bs.as_of)).days
                plan["next_earnings_date"] = ned
                if 0 <= days <= play.max_hold * 1.5:
                    warnings.append(f"Earnings on {ned} fall inside the holding window: the stop cannot protect against an overnight gap.")
        except Exception:  # noqa: BLE001
            pass

    st, _ = edge_stats(edge)
    edge_ok = bool(st.get("expectancy_r_95ci") and st["expectancy_r_95ci"][0] > 0)
    edge_bad = bool(st.get("expectancy_r") is not None and st.get("expectancy_r", 0) <= 0)
    if bs.synthetic:
        verdict = "DEMO_ONLY"
        reasons.insert(0, "Built on synthetic prices: do not trade from this.")
    elif key not in active:
        verdict = "WATCH"
    elif sizing["shares"] <= 0:
        verdict = "PASS"
        reasons.append(f"Sizing returned zero shares ({sizing.get('reason', sizing.get('binding_limit'))}).")
    elif edge_bad:
        verdict = "PASS"
    elif edge_ok:
        verdict = "TAKE"
    else:
        verdict = "CONSIDER"
    plan["verdict"] = verdict
    plan["reasons"] = reasons
    plan["warnings"] = warnings
    if sizing["shares"] > 0:
        limit = round(entry * 1.002, 2)  # marketable limit: caps the price paid if it gaps up at the open
        plan["proposed_order"] = {"symbol": symbol, "side": "buy", "qty": int(sizing["shares"]), "order_type": "limit",
                                  "limit_price": limit, "time_in_force": "day", "stop_loss_price": round(stop, 2),
                                  "take_profit_price": round(target, 2) if target else None,
                                  "order_class": "bracket" if target else "oto",
                                  "note": "Paper trading by default. Nothing is sent until you approve it."}
    return plan
