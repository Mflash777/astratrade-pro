"""Technical indicators computed bar-by-bar with no look-ahead (each value uses only data up to that bar)."""

from __future__ import annotations

import numpy as np
import pandas as pd


def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    """Wilder's RSI (the version Finviz, TradingView and most charting tools show)."""
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rs = up / dn.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(dn != 0, 100.0)


def true_range(df: pd.DataFrame) -> pd.Series:
    pc = df["close"].shift(1)
    return pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return true_range(df).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def enrich(df: pd.DataFrame) -> pd.DataFrame:
    """Add the columns the screener and plays use. Input: date/open/high/low/close/volume."""
    out = df.copy()
    c, v = out["close"], out["volume"]
    for n in (10, 20, 50, 200):
        out[f"sma{n}"] = sma(c, n)
    out["ema21"] = ema(c, 21)
    out["rsi14"] = rsi(c, 14)
    out["rsi2"] = rsi(c, 2)
    out["atr14"] = atr(out, 14)
    out["atr_pct"] = out["atr14"] / c * 100
    out["avg_vol20"] = v.rolling(20, min_periods=20).mean()
    out["avg_dollar_vol20"] = (c * v).rolling(20, min_periods=20).mean()
    out["rel_volume"] = v / out["avg_vol20"].shift(1)
    out["high_20"] = out["high"].rolling(20, min_periods=20).max()
    out["low_20"] = out["low"].rolling(20, min_periods=20).min()
    out["high_252"] = out["high"].rolling(252, min_periods=120).max()
    out["low_252"] = out["low"].rolling(252, min_periods=120).min()
    out["dist_52w_high_pct"] = (c / out["high_252"] - 1) * 100
    out["dist_52w_low_pct"] = (c / out["low_252"] - 1) * 100
    out["dist_ema21_pct"] = (c / out["ema21"] - 1) * 100
    out["gap_pct"] = (out["open"] / c.shift(1) - 1) * 100
    out["change_pct"] = c.pct_change() * 100
    for name, n in (("perf_1w", 5), ("perf_1m", 21), ("perf_3m", 63), ("perf_6m", 126), ("perf_1y", 252)):
        out[name] = (c / c.shift(n) - 1) * 100
    out["mom_12_1"] = (c.shift(21) / c.shift(252) - 1) * 100  # classic 12-month momentum skipping the last month
    out["vol_20d_ann"] = c.pct_change().rolling(20).std() * np.sqrt(252) * 100
    return out
