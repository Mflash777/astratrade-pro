"""Custom stock screener with Finviz-style filters, computed from our own checked bars.

Filters are a dict of ``field -> rule``. Rules:

* ``">10"``, ``">=10"``, ``"<30"``, ``"<=30"``, ``"=1"``   numeric comparisons
* ``"10..50"``                                          inclusive range
* ``"above:sma200"`` / ``"below:sma50"``                compare against another field on the same bar

Fields are the columns from :func:`quant.indicators.enrich`, e.g. ``close``, ``rsi14``, ``rsi2``,
``rel_volume``, ``atr_pct``, ``avg_dollar_vol20``, ``dist_52w_high_pct``, ``perf_3m``, ``mom_12_1``,
``sma50``, ``sma200``, ``gap_pct``, ``vol_20d_ann``.

Why not scrape Finviz? Its terms forbid automated scraping of the free site. If you pay for
Finviz Elite, set ``FINVIZ_ELITE_TOKEN`` and :func:`finviz_elite_export` pulls their official CSV export.
"""

from __future__ import annotations

import io
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pandas as pd

from .data import BarSet, DataUnavailable, load_bars
from .indicators import enrich

# Liquid large caps and ETFs across every sector. Override with your own list or Alpaca's most-actives.
DEFAULT_UNIVERSE = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "AMD", "ORCL", "CRM", "ADBE", "NFLX", "INTC", "QCOM",
    "MU", "AMAT", "PANW", "NOW", "UBER", "SHOP", "PLTR", "CRWD", "SNOW", "ANET",
    "JPM", "BAC", "GS", "MS", "WFC", "C", "V", "MA", "AXP", "PYPL", "SCHW", "BLK",
    "UNH", "JNJ", "LLY", "PFE", "MRK", "ABBV", "TMO", "ISRG", "AMGN", "VRTX",
    "WMT", "COST", "PG", "KO", "PEP", "MCD", "NKE", "SBUX", "HD", "LOW", "TGT",
    "XOM", "CVX", "COP", "SLB", "OXY",
    "CAT", "DE", "BA", "GE", "HON", "LMT", "RTX", "UPS", "UNP",
    "NEE", "DUK", "SO", "LIN", "FCX", "PLD", "AMT", "DIS", "CMCSA", "T", "VZ",
    "SPY", "QQQ", "IWM", "DIA", "XLK", "XLF", "XLE", "XLV", "XLY", "XLP", "XLI", "XLU", "SMH", "TLT", "GLD",
]

PRESETS: dict[str, dict[str, Any]] = {
    "oversold_uptrend": {
        "label": "Oversold in a long-term uptrend",
        "filters": {"close": "above:sma200", "rsi14": "<35", "avg_dollar_vol20": ">20000000", "close_min": ">10"},
        "sort": "rsi14", "ascending": True},
    "short_term_pullback": {
        "label": "2-day RSI washout above the 200-day (Connors-style)",
        "filters": {"close": "above:sma200", "rsi2": "<10", "avg_dollar_vol20": ">20000000"},
        "sort": "rsi2", "ascending": True},
    "breakout_52w": {
        "label": "At or near a 52-week high on heavy volume",
        "filters": {"dist_52w_high_pct": ">-1.5", "rel_volume": ">1.5", "avg_dollar_vol20": ">20000000"},
        "sort": "rel_volume", "ascending": False},
    "momentum_leaders": {
        "label": "12-1 month momentum leaders in confirmed uptrends",
        "filters": {"mom_12_1": ">20", "close": "above:sma50", "sma50": "above:sma200", "avg_dollar_vol20": ">20000000"},
        "sort": "mom_12_1", "ascending": False},
    "pullback_to_21ema": {
        "label": "Uptrend pulling back to the 21-day EMA",
        "filters": {"sma50": "above:sma200", "close": "above:sma50", "dist_ema21_pct": "-1.5..1.5", "avg_dollar_vol20": ">20000000"},
        "sort": "perf_3m", "ascending": False},
    "unusual_volume": {
        "label": "Unusual volume (2x+ the 20-day average)",
        "filters": {"rel_volume": ">2", "close_min": ">5", "avg_vol20": ">500000"},
        "sort": "rel_volume", "ascending": False},
    "low_volatility_trend": {
        "label": "Steady uptrends with low volatility",
        "filters": {"close": "above:sma200", "sma50": "above:sma200", "vol_20d_ann": "<25", "perf_6m": ">5"},
        "sort": "perf_6m", "ascending": False},
}

_NUM = re.compile(r"^(>=|<=|>|<|=)\s*(-?\d+(\.\d+)?)$")
_RANGE = re.compile(r"^(-?\d+(\.\d+)?)\s*\.\.\s*(-?\d+(\.\d+)?)$")
_ALIASES = {"close_min": "close", "price": "close"}


def _parse(rule: str) -> tuple[str, Any]:
    rule = str(rule).strip()
    if rule.startswith(("above:", "below:")):
        side, other = rule.split(":", 1)
        return side, other.strip()
    m = _NUM.match(rule)
    if m:
        return m.group(1), float(m.group(2))
    m = _RANGE.match(rule)
    if m:
        return "range", (float(m.group(1)), float(m.group(3)))
    raise ValueError(f"Bad filter rule {rule!r}: use >x, <x, >=x, <=x, =x, a..b, above:field or below:field")


def _test(row: pd.Series, field: str, rule: str) -> bool:
    op, arg = _parse(rule)
    val = row.get(_ALIASES.get(field, field))
    if val is None or pd.isna(val):
        return False
    if op in ("above", "below"):
        ov = row.get(arg)
        if ov is None or pd.isna(ov):
            return False
        return bool(val > ov) if op == "above" else bool(val < ov)
    if op == "range":
        return bool(arg[0] <= val <= arg[1])
    return bool({">": val > arg, ">=": val >= arg, "<": val < arg, "<=": val <= arg, "=": val == arg}[op])


def validate_filters(filters: dict[str, str]) -> None:
    for rule in filters.values():
        _parse(rule)


SHOW = ["close", "change_pct", "rel_volume", "rsi14", "rsi2", "atr_pct", "sma50", "sma200", "dist_52w_high_pct",
        "perf_1m", "perf_3m", "mom_12_1", "vol_20d_ann", "avg_dollar_vol20"]


def _latest(symbol: str, allow_synthetic: bool) -> tuple[pd.Series | None, BarSet | None, str | None]:
    try:
        bs = load_bars(symbol, 400, allow_synthetic=allow_synthetic)
    except DataUnavailable as exc:
        return None, None, str(exc)
    e = enrich(bs.df)
    return e.iloc[-1], bs, None


def screen(filters: dict[str, str] | None = None, preset: str | None = None, universe: list[str] | None = None,
           sort: str | None = None, ascending: bool | None = None, limit: int = 25,
           allow_synthetic: bool = False) -> dict[str, Any]:
    if preset:
        if preset not in PRESETS:
            raise ValueError(f"Unknown preset {preset!r}. Available: {', '.join(PRESETS)}")
        p = PRESETS[preset]
        filters = {**p["filters"], **(filters or {})}
        sort = sort or p["sort"]
        ascending = p["ascending"] if ascending is None else ascending
    filters = filters or {}
    validate_filters(filters)
    universe = [s.upper() for s in (universe or DEFAULT_UNIVERSE)]
    with ThreadPoolExecutor(max_workers=int(os.getenv("QUANT_WORKERS", "8"))) as ex:
        results = list(ex.map(lambda s: (s, *_latest(s, allow_synthetic)), universe))
    rows, skipped, sources, warnings = [], [], set(), {}
    for sym, row, bs, err in results:
        if row is None or bs is None:
            skipped.append({"symbol": sym, "reason": err})
            continue
        sources.add(bs.source)
        if bs.warnings:
            warnings[sym] = bs.warnings
        if all(_test(row, f, r) for f, r in filters.items()):
            rec = {"symbol": sym, "as_of": bs.as_of, "source": bs.source}
            rec.update({k: (None if pd.isna(row.get(k)) else round(float(row.get(k)), 3)) for k in SHOW})
            rows.append(rec)
    if sort:
        rows.sort(key=lambda r: (r.get(sort) is None, r.get(sort) if r.get(sort) is not None else 0), reverse=not ascending)
        if not ascending:  # keep None last when sorting descending
            rows.sort(key=lambda r: r.get(sort) is None)
    return {"preset": preset, "filters": filters, "universe_size": len(universe), "matches": len(rows),
            "results": rows[:limit], "skipped": skipped, "data_sources": sorted(sources), "data_warnings": warnings,
            "synthetic": "synthetic" in sources}


def finviz_elite_export(filter_string: str, view: str = "111") -> pd.DataFrame | None:
    """Official Finviz Elite CSV export (paid). ``filter_string`` is the ``f=`` part of a Finviz screener URL,
    e.g. ``"cap_largeover,ta_rsi_os30"``. Returns None without a token."""
    token = os.getenv("FINVIZ_ELITE_TOKEN")
    if not token:
        return None
    import httpx
    try:
        r = httpx.get("https://elite.finviz.com/export.ashx", params={"v": view, "f": filter_string, "auth": token}, timeout=30)
        r.raise_for_status()
        return pd.read_csv(io.StringIO(r.text))
    except Exception:
        return None
