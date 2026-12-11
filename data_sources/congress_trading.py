"""Congressional stock-trading disclosures (STOCK Act periodic transaction reports).

The free Senate/House Stock Watcher feeds this module used before have shut down (their S3 buckets
now return 403), so live data now needs one of:

* ``FMP_API_KEY``    Financial Modeling Prep ``/stable/senate-trades`` and ``/stable/house-trades`` (free tier exists)
* ``QUIVER_API_KEY`` Quiver Quantitative congressional trading feed (paid)

Without either, a clearly-marked mock feed is used for demos and its signal carries almost no weight.

Realism note: members have up to 45 days to disclose, so a trade is only knowable on its *disclosure* date.
Signals here use the disclosure date, ignore anything disclosed more than 90 days ago, and weight trades by
the midpoint of their reported dollar range.
"""

from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from .base import Signal, SignalSource

FMP_BASE = "https://financialmodelingprep.com/stable"
QUIVER_CONGRESS_URL = "https://api.quiverquant.com/beta/historical/congresstrading/{symbol}"
LOOKBACK_DAYS = 90


def amount_midpoint(text: str) -> float:
    nums = [float(x.replace(",", "")) for x in re.findall(r"\$?([\d,]+)", text or "") if x.replace(",", "").isdigit()]
    if len(nums) >= 2:
        return (nums[0] + nums[1]) / 2
    return nums[0] if nums else 8_000.0


def _side(text: str) -> str:
    t = (text or "").lower()
    if "purchase" in t or t in ("buy", "p"):
        return "buy"
    if "sale" in t or "sell" in t or t == "s":
        return "sell"
    return "other"


def _fmp(symbol: str) -> list[dict[str, Any]] | None:
    key = os.getenv("FMP_API_KEY")
    if not key:
        return None
    out: list[dict[str, Any]] = []
    ok = False
    for chamber in ("senate", "house"):
        try:
            r = httpx.get(f"{FMP_BASE}/{chamber}-trades", params={"symbol": symbol.upper(), "apikey": key}, timeout=12)
            if r.status_code >= 400:
                continue
            rows = r.json()
            if not isinstance(rows, list):
                continue
            ok = True
            for row in rows:
                name = row.get("representative") or " ".join(x for x in (row.get("firstName"), row.get("lastName")) if x) or row.get("office", "")
                out.append({"chamber": chamber, "representative": name or "Unknown", "transaction": row.get("type", ""),
                            "side": _side(row.get("type", "")), "amount_range": row.get("amount", ""),
                            "transaction_date": row.get("transactionDate", ""), "disclosure_date": row.get("disclosureDate", ""),
                            "owner": row.get("owner", ""), "source": "fmp", "link": row.get("link", "")})
        except (httpx.HTTPError, ValueError):
            continue
    return out if ok else None


def _quiver(symbol: str) -> list[dict[str, Any]] | None:
    key = os.getenv("QUIVER_API_KEY")
    if not key:
        return None
    try:
        r = httpx.get(QUIVER_CONGRESS_URL.format(symbol=symbol.upper()),
                      headers={"Authorization": f"Bearer {key}", "Accept": "application/json"}, timeout=12)
        r.raise_for_status()
        rows = r.json()
        return [{"chamber": (row.get("House") or "congress").lower(), "representative": row.get("Representative", "Unknown"),
                 "transaction": row.get("Transaction", ""), "side": _side(row.get("Transaction", "")),
                 "amount_range": row.get("Range") or str(row.get("Amount", "")),
                 "transaction_date": row.get("TransactionDate", ""), "disclosure_date": row.get("ReportDate", ""),
                 "party": row.get("Party", ""), "source": "quiver"} for row in rows]
    except Exception:
        return None


def _mock_trades(symbol: str, rng) -> list[dict[str, Any]]:
    out = []
    for _ in range(rng.randint(0, 4)):
        d = datetime.now(timezone.utc) - timedelta(days=rng.randint(1, 60))
        t = rng.choice(["Purchase", "Sale (Full)", "Sale (Partial)"])
        out.append({"chamber": rng.choice(["senate", "house"]), "representative": "[MOCK] Member", "transaction": t, "side": _side(t),
                    "amount_range": rng.choice(["$1,001 - $15,000", "$15,001 - $50,000", "$50,001 - $100,000"]),
                    "transaction_date": (d - timedelta(days=20)).strftime("%Y-%m-%d"), "disclosure_date": d.strftime("%Y-%m-%d"),
                    "source": "mock"})
    return out


def _parse_date(s: str) -> date | None:
    try:
        return datetime.strptime((s or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def get_congress_trades(symbol: str, rng=None) -> dict[str, Any]:
    """``{"trades": [...], "live": bool, "source": str}``. ``live`` is False only for the mock fallback."""
    for fn, name in ((_fmp, "fmp"), (_quiver, "quiver")):
        trades = fn(symbol)
        if trades is not None:
            trades.sort(key=lambda t: t.get("disclosure_date") or t.get("transaction_date") or "", reverse=True)
            return {"trades": trades[:50], "live": True, "source": name}
    if rng is not None:
        return {"trades": _mock_trades(symbol, rng), "live": False, "source": "mock"}
    return {"trades": [], "live": False, "source": "none",
            "note": "Set FMP_API_KEY or QUIVER_API_KEY for congressional trading data."}


def summarize(trades: list[dict[str, Any]], today: date | None = None) -> dict[str, Any]:
    today = today or datetime.now(timezone.utc).date()
    recent, lags = [], []
    for t in trades:
        disc, txn = _parse_date(t.get("disclosure_date", "")), _parse_date(t.get("transaction_date", ""))
        if disc and txn:
            lags.append((disc - txn).days)
        when = disc or txn
        if when and (today - when).days <= LOOKBACK_DAYS:
            recent.append(t)
    buy_usd = sum(amount_midpoint(t["amount_range"]) for t in recent if t.get("side") == "buy")
    sell_usd = sum(amount_midpoint(t["amount_range"]) for t in recent if t.get("side") == "sell")
    total = buy_usd + sell_usd
    return {"recent_trades": len(recent), "buy_usd_est": round(buy_usd), "sell_usd_est": round(sell_usd),
            "net_flow_score": round((buy_usd - sell_usd) / total, 3) if total else 0.0,
            "members": sorted({t.get("representative", "") for t in recent}),
            "median_disclosure_lag_days": sorted(lags)[len(lags) // 2] if lags else None}


class CongressTradingSource(SignalSource):
    name = "congress_trading"
    category = "political"

    def fetch(self, symbol: str) -> list[Signal]:
        result = get_congress_trades(symbol, self.rng(symbol, "congress"))
        s = summarize(result["trades"])
        live = result["live"]
        if s["recent_trades"] == 0:
            return [Signal(self.name, self.category, symbol, f"No congressional trades disclosed in the last {LOOKBACK_DAYS} days",
                           score=0.0, confidence=0.2 if live else 0.0,
                           details={**s, "trades": result["trades"][:10], "live": live, "mock": not live})]
        # Research on following congressional trades is mixed, so even live data is a modest-confidence signal.
        score = max(-1.0, min(1.0, s["net_flow_score"] * min(1.0, s["recent_trades"] / 4)))
        tag = "" if live else " [MOCK]"
        return [Signal(self.name, self.category, symbol,
                       f"{s['recent_trades']} congressional trade(s) disclosed in {LOOKBACK_DAYS}d: ~${s['buy_usd_est']:,} bought, "
                       f"~${s['sell_usd_est']:,} sold{tag}",
                       score=score, confidence=0.4 if live else 0.05,
                       details={**s, "trades": result["trades"][:15], "live": live, "source": result["source"], "mock": not live})]
