"""Alpaca Market Data API client (https://docs.alpaca.markets/docs/about-market-data-api).

Uses the same ``ALPACA_API_KEY`` / ``ALPACA_SECRET_KEY`` as the brokerage connector.
A free Alpaca account (paper trading is enough) gets:

* historical bars (``feed=iex`` on the free plan; ``sip`` = all US exchanges on the paid plan),
* latest snapshots (quote, trade, daily and previous-day bar),
* the Benzinga news feed (``/v1beta1/news``),
* screeners: most-active stocks and top movers (``/v1beta1/screener/...``).

Every function returns ``None`` (or an empty list) when keys are missing or the request fails,
so callers can fall back to another source and record which source actually answered.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pandas as pd

DATA_URL = "https://data.alpaca.markets"
PAPER_TRADING_URL = "https://paper-api.alpaca.markets"


def _keys() -> tuple[str, str] | None:
    key, secret = os.getenv("ALPACA_API_KEY", ""), os.getenv("ALPACA_SECRET_KEY", "")
    return (key, secret) if key and secret else None


def configured() -> bool:
    return _keys() is not None


def feed() -> str:
    """``iex`` works on the free plan; set ``ALPACA_DATA_FEED=sip`` if you pay for the full consolidated feed."""
    return os.getenv("ALPACA_DATA_FEED", "iex").lower()


def _get(base: str, path: str, params: dict[str, Any] | None = None, timeout: float = 15) -> Any | None:
    keys = _keys()
    if not keys:
        return None
    try:
        r = httpx.get(f"{base}{path}", params=params or {}, timeout=timeout,
                      headers={"APCA-API-KEY-ID": keys[0], "APCA-API-SECRET-KEY": keys[1]})
        if r.status_code >= 400:
            return None
        return r.json()
    except (httpx.HTTPError, ValueError):
        return None


def daily_bars(symbol: str, days: int, adjusted: bool = True) -> pd.DataFrame | None:
    """Daily OHLCV, split- and dividend-adjusted when ``adjusted`` (needed for honest backtests).

    Follows ``next_page_token`` so long histories are not silently truncated.
    """
    start = (datetime.now(timezone.utc) - timedelta(days=int(days * 1.6) + 10)).strftime("%Y-%m-%d")
    params: dict[str, Any] = {"timeframe": "1Day", "start": start, "limit": 10000, "feed": feed(),
                              "adjustment": "all" if adjusted else "raw", "sort": "asc"}
    rows: list[dict[str, Any]] = []
    for _ in range(20):
        data = _get(DATA_URL, f"/v2/stocks/{symbol.upper()}/bars", params)
        if not data:
            break
        rows.extend(data.get("bars") or [])
        token = data.get("next_page_token")
        if not token:
            break
        params["page_token"] = token
    if not rows:
        return None
    df = pd.DataFrame(rows).rename(columns={"t": "date", "o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
    df["date"] = pd.to_datetime(df["date"], utc=True).dt.tz_convert("America/New_York").dt.tz_localize(None).dt.normalize()
    return df[["date", "open", "high", "low", "close", "volume"]].tail(days).reset_index(drop=True)


def snapshots(symbols: list[str]) -> dict[str, Any]:
    data = _get(DATA_URL, "/v2/stocks/snapshots", {"symbols": ",".join(s.upper() for s in symbols), "feed": feed()})
    return data or {}


def news(symbols: list[str] | None = None, limit: int = 20, days: int = 7) -> list[dict[str, Any]]:
    """Benzinga headlines via Alpaca. Each item keeps its source and publish time for attribution."""
    params: dict[str, Any] = {"limit": min(limit, 50), "sort": "desc",
                              "start": (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if symbols:
        params["symbols"] = ",".join(s.upper() for s in symbols)
    data = _get(DATA_URL, "/v1beta1/news", params)
    out = []
    for n in (data or {}).get("news", []):
        out.append({"headline": n.get("headline", ""), "summary": n.get("summary", ""), "source": n.get("source", "benzinga"),
                    "author": n.get("author", ""), "published_at": n.get("created_at", ""), "url": n.get("url", ""),
                    "symbols": n.get("symbols", []), "provider": "alpaca_news"})
    return out


def most_actives(top: int = 20, by: str = "volume") -> list[dict[str, Any]]:
    data = _get(DATA_URL, "/v1beta1/screener/stocks/most-actives", {"by": by, "top": top})
    return (data or {}).get("most_actives", [])


def movers(top: int = 20) -> dict[str, list[dict[str, Any]]]:
    data = _get(DATA_URL, "/v1beta1/screener/stocks/movers", {"top": top}) or {}
    return {"gainers": data.get("gainers", []), "losers": data.get("losers", [])}


def market_clock() -> dict[str, Any] | None:
    """Is the market open, and when does it next open/close. Read-only; uses the paper endpoint."""
    return _get(PAPER_TRADING_URL, "/v2/clock")


def asset(symbol: str) -> dict[str, Any] | None:
    """Tradability flags (tradable, fractionable, shortable, easy_to_borrow) for a symbol."""
    return _get(PAPER_TRADING_URL, f"/v2/assets/{symbol.upper()}")
