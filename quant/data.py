"""Price data with provenance and quality checks.

The old ``get_history`` silently fell back to synthetic prices when Yahoo and Alpaca were
unreachable, which made demo numbers look like real backtests. Here every bar set carries:

* ``source``      which provider answered (``alpaca`` / ``yahoo`` / ``synthetic``),
* ``adjusted``    whether prices are split- and dividend-adjusted,
* ``as_of``       date of the last bar, and how many business days old it is,
* ``warnings``    anything the quality checks found (gaps, bad OHLC, stale data, likely unadjusted splits).

Synthetic data is refused unless the caller passes ``allow_synthetic=True`` (tests, offline demos),
and results built on it are labelled ``synthetic`` all the way up to the API and CLI.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from data_sources import alpaca_data
from data_sources.market_data import synthetic_history

_CACHE: dict[tuple[str, int, bool], tuple[float, "BarSet"]] = {}
CACHE_TTL = int(os.getenv("QUANT_CACHE_SECONDS", "300"))


class DataUnavailable(RuntimeError):
    """Raised when no real data source answered and synthetic data was not allowed."""


@dataclass
class BarSet:
    symbol: str
    df: pd.DataFrame
    source: str
    adjusted: bool
    warnings: list[str] = field(default_factory=list)

    @property
    def synthetic(self) -> bool:
        return self.source == "synthetic"

    @property
    def as_of(self) -> str:
        return str(pd.Timestamp(self.df["date"].iloc[-1]).date()) if len(self.df) else ""

    def provenance(self) -> dict[str, Any]:
        return {"symbol": self.symbol, "source": self.source, "adjusted": self.adjusted, "bars": int(len(self.df)),
                "first": str(pd.Timestamp(self.df["date"].iloc[0]).date()) if len(self.df) else "",
                "as_of": self.as_of, "synthetic": self.synthetic, "warnings": list(self.warnings)}


def _yahoo(symbol: str, days: int, adjusted: bool) -> pd.DataFrame | None:
    try:
        import yfinance as yf
    except ImportError:
        return None
    try:
        years = max(1, int(np.ceil(days / 252)) + 1)
        hist = yf.Ticker(symbol).history(period=f"{years}y" if years <= 10 else "max", interval="1d", auto_adjust=adjusted)
        if hist is None or hist.empty:
            return None
        df = hist.reset_index().rename(columns={"Date": "date", "Open": "open", "High": "high", "Low": "low",
                                                "Close": "close", "Volume": "volume"})
        df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None).dt.normalize()
        return df[["date", "open", "high", "low", "close", "volume"]].tail(days).reset_index(drop=True)
    except Exception:
        return None


def quality_check(df: pd.DataFrame, adjusted: bool, now: datetime | None = None) -> list[str]:
    """Return human-readable problems with a daily OHLCV frame. An empty list means it looks clean."""
    w: list[str] = []
    if df.empty:
        return ["no bars"]
    cols = ["open", "high", "low", "close"]
    if df[cols + ["volume"]].isna().any().any():
        w.append(f"{int(df[cols].isna().any(axis=1).sum())} bars with missing prices")
    if (df[cols] <= 0).any().any():
        w.append("non-positive prices present")
    bad = (df["high"] < df[["open", "close", "low"]].max(axis=1) - 1e-6) | (df["low"] > df[["open", "close", "high"]].min(axis=1) + 1e-6)
    if bad.any():
        w.append(f"{int(bad.sum())} bars where high/low do not contain open/close")
    if df["date"].duplicated().any():
        w.append("duplicate dates")
    gaps = df["date"].diff().dt.days.fillna(1)
    if (gaps > 5).any():
        w.append(f"{int((gaps > 5).sum())} gaps longer than 5 calendar days (missing data or halts)")
    jumps = df["close"].pct_change().abs()
    if not adjusted and (jumps > 0.45).any():
        w.append("overnight moves above 45% in unadjusted data: possible split, backtests will be wrong")
    elif (jumps > 0.6).any():
        w.append("a daily move above 60%: check for a bad print or corporate action")
    if (df["volume"].tail(20) == 0).sum() > 3:
        w.append("several zero-volume days recently: thinly traded or bad feed")
    now = now or datetime.now()
    stale = np.busday_count(pd.Timestamp(df["date"].iloc[-1]).date(), now.date())
    if stale > 4:
        w.append(f"last bar is {int(stale)} business days old")
    return w


def load_bars(symbol: str, days: int = 756, adjusted: bool = True, allow_synthetic: bool = False,
              prefer: str | None = None) -> BarSet:
    """Load daily bars. Source order: Alpaca (if keys set) then Yahoo, unless ``prefer`` or
    ``QUANT_DATA_SOURCE`` says otherwise. Synthetic only when explicitly allowed."""
    symbol = symbol.upper()
    key = (symbol, days, adjusted)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL and (allow_synthetic or not hit[1].synthetic):
        return hit[1]
    prefer = (prefer or os.getenv("QUANT_DATA_SOURCE") or "").lower()
    order = ["alpaca", "yahoo"] if prefer != "yahoo" else ["yahoo", "alpaca"]
    if prefer == "synthetic":
        order = []
    df, source = None, ""
    for src in order:
        df = alpaca_data.daily_bars(symbol, days, adjusted) if src == "alpaca" else _yahoo(symbol, days, adjusted)
        if df is not None and len(df) >= min(30, days):
            source = src
            break
        df = None
    if df is None:
        if not allow_synthetic:
            raise DataUnavailable(f"No market data for {symbol}: set Alpaca keys or install yfinance with internet access. "
                                  "Synthetic data is off for real analysis.")
        df, source = synthetic_history(symbol, days).copy(), "synthetic"
    df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    bs = BarSet(symbol, df, source, adjusted if source != "synthetic" else True, quality_check(df, adjusted))
    if bs.synthetic:
        bs.warnings.insert(0, "SYNTHETIC prices: random-walk demo data, not the real market")
    _CACHE[key] = (time.time(), bs)
    return bs


def cross_check(symbol: str, days: int = 60) -> dict[str, Any]:
    """Compare recent closes from Alpaca and Yahoo. Large disagreement means one feed is wrong or stale."""
    a = alpaca_data.daily_bars(symbol, days, True)
    y = _yahoo(symbol, days, True)
    if a is None or y is None:
        return {"symbol": symbol.upper(), "checked": False,
                "reason": "need both Alpaca keys and Yahoo access to cross-check",
                "alpaca": a is not None, "yahoo": y is not None}
    m = a.merge(y, on="date", suffixes=("_alpaca", "_yahoo"))
    if m.empty:
        return {"symbol": symbol.upper(), "checked": False, "reason": "no overlapping dates"}
    diff = (m["close_alpaca"] / m["close_yahoo"] - 1).abs()
    # IEX-only bars can differ slightly from consolidated closes; >0.5% on many days is a red flag.
    return {"symbol": symbol.upper(), "checked": True, "days_compared": int(len(m)),
            "max_close_diff_pct": round(float(diff.max() * 100), 3), "median_close_diff_pct": round(float(diff.median() * 100), 3),
            "days_over_0_5pct": int((diff > 0.005).sum()), "ok": bool(diff.median() < 0.002 and (diff > 0.02).sum() == 0)}
