"""Real fundamentals, analyst forecasts, earnings surprises and insider trades from Yahoo Finance (via ``yfinance``).

No API key. Yahoo has no official public API and rate-limits heavy use, so results are cached and every
function returns ``None`` on any failure, letting callers fall back and label what they used.
"""

from __future__ import annotations

import math
import time
from typing import Any

_CACHE: dict[tuple[str, str], tuple[float, Any]] = {}
TTL = 1800


def _ticker(symbol: str):
    try:
        import yfinance as yf
    except ImportError:
        return None
    return yf.Ticker(symbol.upper())


def _cached(symbol: str, kind: str, fn):
    hit = _CACHE.get((symbol, kind))
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    try:
        val = fn()
    except Exception:
        val = None
    if val is not None:
        _CACHE[(symbol, kind)] = (time.time(), val)
    return val


def _num(x: Any) -> float | None:
    try:
        f = float(x)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


def fundamentals(symbol: str) -> dict[str, Any] | None:
    def go():
        t = _ticker(symbol)
        info = t.info if t is not None else None
        if not info or not info.get("marketCap"):
            return None
        de = _num(info.get("debtToEquity"))
        return {
            "name": info.get("longName") or info.get("shortName") or symbol.upper(),
            "sector": info.get("sector", "Unknown"), "industry": info.get("industry", ""),
            "market_cap": _num(info.get("marketCap")), "pe_ratio": _num(info.get("trailingPE")),
            "forward_pe": _num(info.get("forwardPE")), "peg": _num(info.get("trailingPegRatio") or info.get("pegRatio")),
            "eps": _num(info.get("trailingEps")), "revenue_ttm": _num(info.get("totalRevenue")),
            "profit_margin": _num(info.get("profitMargins")), "roe": _num(info.get("returnOnEquity")),
            "debt_to_equity": de / 100 if de is not None else None,  # Yahoo reports D/E as a percentage
            "beta": _num(info.get("beta")), "revenue_growth_yoy": _num(info.get("revenueGrowth")),
            "earnings_growth_yoy": _num(info.get("earningsGrowth")), "short_pct_float": _num(info.get("shortPercentOfFloat")),
            "source": "yahoo",
        }
    return _cached(symbol.upper(), "fund", go)


def analyst_view(symbol: str) -> dict[str, Any] | None:
    """Analyst ratings counts, price targets and implied upside."""
    def go():
        t = _ticker(symbol)
        if t is None:
            return None
        info = t.info or {}
        price = _num(info.get("currentPrice") or info.get("regularMarketPrice"))
        mean_t = _num(info.get("targetMeanPrice"))
        counts = {"strong_buy": 0, "buy": 0, "hold": 0, "sell": 0, "strong_sell": 0}
        rs = t.recommendations_summary
        if rs is not None and len(rs):
            row = rs.iloc[0]
            counts = {"strong_buy": int(row.get("strongBuy", 0)), "buy": int(row.get("buy", 0)), "hold": int(row.get("hold", 0)),
                      "sell": int(row.get("sell", 0)), "strong_sell": int(row.get("strongSell", 0))}
        if not mean_t and not sum(counts.values()):
            return None
        buy, sell = counts["strong_buy"] + counts["buy"], counts["sell"] + counts["strong_sell"]
        return {"symbol": symbol.upper(), **counts, "buy_total": buy, "sell_total": sell,
                "analysts": _num(info.get("numberOfAnalystOpinions")), "consensus": info.get("recommendationKey", ""),
                "target_mean": mean_t, "target_high": _num(info.get("targetHighPrice")), "target_low": _num(info.get("targetLowPrice")),
                "price": price, "target_upside_pct": round((mean_t / price - 1) * 100, 2) if mean_t and price else None,
                "source": "yahoo"}
    return _cached(symbol.upper(), "analyst", go)


def earnings_surprises(symbol: str, n: int = 4) -> list[dict[str, Any]] | None:
    def go():
        t = _ticker(symbol)
        df = t.get_earnings_dates(limit=n + 4) if t is not None else None
        if df is None or df.empty:
            return None
        df = df.dropna(subset=["Reported EPS"]).head(n)
        out = [{"date": str(idx.date()), "eps_estimate": _num(r.get("EPS Estimate")), "eps_reported": _num(r.get("Reported EPS")),
                "surprise_pct": _num(r.get("Surprise(%)")), "source": "yahoo"} for idx, r in df.iterrows()]
        return out or None
    return _cached(symbol.upper(), "earn", go)


def next_earnings_date(symbol: str) -> str | None:
    def go():
        t = _ticker(symbol)
        df = t.get_earnings_dates(limit=8) if t is not None else None
        if df is None or df.empty:
            return None
        future = df[df["Reported EPS"].isna()]
        return str(future.index.min().date()) if len(future) else None
    return _cached(symbol.upper(), "next_earn", go)


def insider_trades(symbol: str, n: int = 15) -> list[dict[str, Any]] | None:
    """Company insiders' Form 4 trades as summarized by Yahoo."""
    def go():
        t = _ticker(symbol)
        df = t.insider_transactions if t is not None else None
        if df is None or df.empty:
            return None
        rows = []
        for _, r in df.head(n).iterrows():
            text = str(r.get("Text") or r.get("Transaction") or "")
            rows.append({"insider": r.get("Insider"), "position": r.get("Position"), "text": text,
                         "shares": _num(r.get("Shares")), "value": _num(r.get("Value")),
                         "date": str(r.get("Start Date"))[:10], "source": "yahoo"})
        return rows
    return _cached(symbol.upper(), "insider", go)
