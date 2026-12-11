"""Trade setups ("plays"). Each play turns an enriched bar frame into:

* ``entry``   a boolean per bar, decided at that bar's close (the backtester fills at the NEXT bar's open),
* a stop and an optional profit target, both set from ATR at signal time,
* ``exit_rule`` an optional boolean per bar to leave early (also filled at the next open),
* ``max_hold`` bars before a time exit,
* ``rank``    which signal to prefer when there are more candidates than open slots.

All rules use data up to and including the signal bar only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import pandas as pd

Rule = Callable[[pd.DataFrame], pd.Series]


@dataclass(frozen=True)
class Play:
    key: str
    label: str
    description: str
    entry: Rule
    stop_atr: float
    target_r: float | None
    max_hold: int
    exit_rule: Rule | None = None
    rank: str = "rel_volume"
    rank_ascending: bool = False

    def stop_price(self, entry: float, atr: float) -> float:
        return entry - self.stop_atr * atr

    def target_price(self, entry: float, stop: float) -> float | None:
        return None if self.target_r is None else entry + self.target_r * (entry - stop)

    def info(self) -> dict:
        return {"key": self.key, "label": self.label, "description": self.description, "stop_atr": self.stop_atr,
                "target_r": self.target_r, "max_hold_days": self.max_hold, "has_exit_rule": self.exit_rule is not None}


def _liquid(e: pd.DataFrame) -> pd.Series:
    return (e["avg_dollar_vol20"] > 10_000_000) & (e["close"] > 5)


PLAYS: dict[str, Play] = {p.key: p for p in [
    Play("breakout_20d", "20-day breakout",
         "Close above the prior 20-day high, above the 50-day average, on above-average volume.",
         entry=lambda e: (e["close"] > e["high_20"].shift(1)) & (e["close"] > e["sma50"]) & (e["rel_volume"] > 1.2) & _liquid(e),
         stop_atr=2.0, target_r=3.0, max_hold=30, exit_rule=lambda e: e["close"] < e["sma20"], rank="rel_volume"),
    Play("rsi2_pullback", "RSI(2) pullback in an uptrend",
         "Above the 200-day average and 2-day RSI under 10; exit when price closes back above the 10-day average.",
         entry=lambda e: (e["close"] > e["sma200"]) & (e["rsi2"] < 10) & _liquid(e),
         stop_atr=2.5, target_r=None, max_hold=10, exit_rule=lambda e: e["close"] > e["sma10"], rank="rsi2", rank_ascending=True),
    Play("oversold_bounce", "Oversold bounce",
         "14-day RSI under 30 while still above the 200-day average; 2R target.",
         entry=lambda e: (e["close"] > e["sma200"]) & (e["rsi14"] < 30) & _liquid(e),
         stop_atr=2.0, target_r=2.0, max_hold=20, rank="rsi14", rank_ascending=True),
    Play("ema21_pullback", "Trend pullback to the 21-day EMA",
         "50-day above 200-day, price dips to the 21-day EMA intraday and closes above it.",
         entry=lambda e: (e["sma50"] > e["sma200"]) & (e["low"] <= e["ema21"]) & (e["close"] > e["ema21"]) & (e["close"] > e["sma50"]) & _liquid(e),
         stop_atr=1.5, target_r=2.0, max_hold=25, rank="perf_3m"),
    Play("momentum_52w_high", "Momentum near 52-week highs",
         "Within 2% of the 52-week high with strong 12-1 month momentum; ride it until it closes under the 50-day.",
         entry=lambda e: (e["dist_52w_high_pct"] > -2) & (e["mom_12_1"] > 15) & (e["close"] > e["sma50"]) & _liquid(e),
         stop_atr=2.5, target_r=None, max_hold=60, exit_rule=lambda e: e["close"] < e["sma50"], rank="mom_12_1"),
]}


def get_play(key: str) -> Play:
    if key not in PLAYS:
        raise ValueError(f"Unknown play {key!r}. Available: {', '.join(PLAYS)}")
    return PLAYS[key]
