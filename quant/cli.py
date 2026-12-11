"""Command line for the quant engine. Run from the repository root, e.g.

    python -m quant screen --preset oversold_uptrend
    python -m quant plan NVDA --equity 10000
    python -m quant backtest --play rsi2_pullback --years 8 --equity 10000
    python -m quant ladder --play rsi2_pullback --equity 10000 --max-dd 15 --target 12
    python -m quant scenarios AAPL --days 63 --paths 20000
    python -m quant size --equity 10000 --entry 180 --stop 172
    python -m quant check AAPL

Add ``--demo`` to any command to allow synthetic prices when no data source is reachable (results are labelled).
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from dotenv import load_dotenv

from . import DISCLAIMER


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:+.1f}%"


def _print(obj: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, default=str))


def main(argv: list[str] | None = None) -> None:
    load_dotenv()
    ap = argparse.ArgumentParser(prog="python -m quant", description=DISCLAIMER)
    ap.add_argument("--json", action="store_true", help="print the full JSON result")
    ap.add_argument("--demo", action="store_true", help="allow synthetic prices if no real data is reachable")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("screen", help="run a screener preset or custom filters")
    s.add_argument("--preset")
    s.add_argument("--filter", action="append", default=[], help='field=rule, e.g. rsi14="<30" or close=above:sma200')
    s.add_argument("--universe", help="comma-separated symbols")
    s.add_argument("--limit", type=int, default=20)

    p = sub.add_parser("plan", help="full trade plan for one symbol")
    p.add_argument("symbol")
    p.add_argument("--play")
    p.add_argument("--equity", type=float, required=True)
    p.add_argument("--cash", type=float)
    p.add_argument("--risk", type=float, default=1.0, help="risk per trade, %% of equity")

    b = sub.add_parser("backtest", help="portfolio backtest of a play")
    b.add_argument("--play", default="rsi2_pullback")
    b.add_argument("--symbols", help="comma-separated; default: 40 liquid large caps")
    b.add_argument("--years", type=float, default=5)
    b.add_argument("--equity", type=float, default=10_000)
    b.add_argument("--risk", type=float, default=1.0)
    b.add_argument("--max-positions", type=int, default=8)

    lad = sub.add_parser("ladder", help="expected returns and drawdowns at several risk levels")
    lad.add_argument("--play", default="rsi2_pullback")
    lad.add_argument("--equity", type=float, default=10_000)
    lad.add_argument("--max-dd", type=float, default=20)
    lad.add_argument("--target", type=float, help="annual return target in %%")

    sc = sub.add_parser("scenarios", help="multi-model Monte Carlo")
    sc.add_argument("symbol")
    sc.add_argument("--days", type=int, default=21)
    sc.add_argument("--paths", type=int, default=10_000)
    sc.add_argument("--stop", type=float)
    sc.add_argument("--target", type=float)
    sc.add_argument("--no-calibrate", action="store_true")

    z = sub.add_parser("size", help="position size for one trade")
    z.add_argument("--equity", type=float, required=True)
    z.add_argument("--entry", type=float, required=True)
    z.add_argument("--stop", type=float, required=True)
    z.add_argument("--cash", type=float)
    z.add_argument("--risk", type=float, default=1.0)
    z.add_argument("--win-rate", type=float)
    z.add_argument("--payoff", type=float)

    c = sub.add_parser("check", help="data provenance, quality checks and Alpaca-vs-Yahoo cross-check")
    c.add_argument("symbol")

    a = ap.parse_args(argv)
    from .data import DataUnavailable
    try:
        _run(a)
    except DataUnavailable as exc:
        print(f"Data unavailable: {exc}\nAdd Alpaca keys to .env, or install yfinance, or use --demo for synthetic data.", file=sys.stderr)
        sys.exit(2)


def _run(a: argparse.Namespace) -> None:
    from .sizing import RiskConfig
    if a.cmd == "screen":
        from .screener import screen
        filters = dict(f.split("=", 1) for f in a.filter)
        res = screen(filters or None, a.preset, a.universe.split(",") if a.universe else None, limit=a.limit, allow_synthetic=a.demo)
        _print(res, a.json)
        if not a.json:
            if res["synthetic"]:
                print("!! SYNTHETIC DATA: demo only")
            print(f"{res['matches']} matches of {res['universe_size']} (sources: {', '.join(res['data_sources'])})")
            for r in res["results"]:
                print(f"  {r['symbol']:6} ${r['close']:>9,.2f}  RSI14 {r['rsi14'] or 0:5.1f}  RSI2 {r['rsi2'] or 0:5.1f}  "
                      f"relvol {r['rel_volume'] or 0:4.1f}  3m {r['perf_3m'] or 0:+6.1f}%  52wH {r['dist_52w_high_pct'] or 0:+6.1f}%")
            if res["skipped"]:
                print(f"  ({len(res['skipped'])} symbols skipped: no data)")
    elif a.cmd == "plan":
        from .trade_plan import build_plan
        res = build_plan(a.symbol, a.play, a.equity, a.cash, RiskConfig(risk_per_trade_pct=a.risk), allow_synthetic=a.demo)
        _print(res, a.json)
        if not a.json:
            print(f"{res['symbol']} @ ${res['price']} (as of {res['as_of']}, {res['data']['source']})  VERDICT: {res['verdict']}")
            print(f"  plays triggering today: {', '.join(res['plays_triggered_today']) or 'none'}")
            if "play" in res:
                print(f"  {res['play']['label']}: stop ${res['stop']}  target {('$' + str(res['target'])) if res['target'] else 'exit rule'}")
                sz = res["sizing"]
                print(f"  size: {sz['shares']:g} shares = ${sz['position_value']:,.0f} ({sz['position_pct_of_equity']}% of equity), "
                      f"${sz['dollars_at_risk']:,.0f} at risk; binding limit: {sz['binding_limit']}")
                scn = res["scenarios"]
                print(f"  {scn['total_paths']:,} simulated paths over {scn['horizon_days']}d: median {scn['return_pct'][50]:+.1f}%, "
                      f"5-95% range {scn['return_pct'][5]:+.1f}% to {scn['return_pct'][95]:+.1f}%")
            for r in res["reasons"]:
                print(f"  - {r}")
            for w in res["warnings"]:
                print(f"  ! {w}")
    elif a.cmd == "backtest":
        from .backtest import run_backtest
        from .screener import DEFAULT_UNIVERSE
        syms = a.symbols.split(",") if a.symbols else DEFAULT_UNIVERSE[:40]
        res = run_backtest(syms, a.play, a.years, a.equity, RiskConfig(risk_per_trade_pct=a.risk, max_positions=a.max_positions),
                           allow_synthetic=a.demo)
        _print(res, a.json)
        if not a.json:
            if res["synthetic"]:
                print("!! SYNTHETIC DATA: these numbers mean nothing about the real market")
            print(f"{res['play']['label']} on {len(res['symbols'])} symbols, {res['years']} years, ${a.equity:,.0f} start -> ${res['final_equity']:,.0f}")
            for name in ("full_period", "in_sample", "out_of_sample"):
                seg = res[name]
                if not seg:
                    continue
                m, t = seg["metrics"], seg["trade_stats"]
                print(f"  {name:14} {seg['start']}..{seg['end']}  CAGR {_pct(m['cagr'])}  maxDD {_pct(m['max_drawdown'])}  "
                      f"Sharpe {m['sharpe']:.2f}  trades {t.get('trades', 0)}  win {_pct(t.get('win_rate'))}  "
                      f"avg {t.get('expectancy_r', 0):+.2f}R  95%CI {t.get('expectancy_r_95ci')}")
            if res["benchmark"]:
                bm = res["benchmark"]["metrics"]
                print(f"  SPY buy&hold   CAGR {_pct(bm['cagr'])}  maxDD {_pct(bm['max_drawdown'])}  Sharpe {bm['sharpe']:.2f}")
            print(f"  average exposure {res['avg_exposure'] * 100:.0f}% of equity")
            for cav in res["caveats"]:
                print(f"  * {cav}")
    elif a.cmd == "ladder":
        from .sizing import risk_ladder
        from .trade_plan import play_edge
        edge = play_edge(a.play, a.demo)
        res = risk_ladder(edge["trade_r"], edge["full"].get("trades_per_year") or 10, a.equity, a.max_dd, a.target)
        _print(res, a.json)
        if not a.json:
            if edge["synthetic"]:
                print("!! SYNTHETIC DATA")
            if not res.get("ok"):
                print(res["reason"])
                return
            print(f"{a.play}: {res['trades_sampled']} backtest trades, {res['trades_per_year']}/yr, avg {res['mean_r']:+.2f}R, "
                  f"{res['simulations']:,} simulated years per row")
            for r in res["ladder"]:
                extra = f"  P(hit {a.target}%) {r['prob_hit_target']:.0%}" if a.target is not None else ""
                print(f"  risk {r['risk_per_trade_pct']:>4}%/trade: median {r['return_pct'][50]:+6.1f}%  "
                      f"5-95% {r['return_pct'][5]:+6.1f}..{r['return_pct'][95]:+6.1f}%  maxDD p95 {r['max_drawdown_pct'][95]:5.1f}%  "
                      f"P(loss) {r['prob_loss']:.0%}{extra}")
            print(f"  recommended: {res['recommended_risk_per_trade_pct']}% per trade ({res['recommendation_reason']})")
            if res.get("warning"):
                print(f"  ! {res['warning']}")
    elif a.cmd == "scenarios":
        from .scenarios import run_scenarios
        res = run_scenarios(a.symbol, a.days, a.paths, stop=a.stop, target=a.target, do_calibrate=not a.no_calibrate, allow_synthetic=a.demo)
        _print(res, a.json)
        if not a.json:
            if res["synthetic"]:
                print("!! SYNTHETIC DATA")
            print(f"{res['symbol']} ${res['price']} as of {res['as_of']}: {res['total_paths']:,} paths, {res['horizon_days']} trading days")
            for name, blk in list(res["models"].items()) + [("ENSEMBLE", res["ensemble"])]:
                cal = res["calibration"].get(name, {})
                print(f"  {name:9} median {blk['return_pct'][50]:+6.1f}%  likely {blk['most_likely_range_pct'][0]:+.1f}..{blk['most_likely_range_pct'][1]:+.1f}%  "
                      f"5-95% {blk['return_pct'][5]:+6.1f}..{blk['return_pct'][95]:+6.1f}%  P(up) {blk['prob_up']:.0%}  "
                      f"CVaR95 {blk['cvar_95_pct']:+.1f}%" + (f"  past 90%-range hit rate {cal['coverage_90']:.0%}" if cal else ""))
            print(f"  weights: {res['ensemble_weights']}  model disagreement {res['model_disagreement_pct']} pts")
    elif a.cmd == "size":
        from .sizing import position_size
        res = position_size(a.equity, a.entry, a.stop, RiskConfig(risk_per_trade_pct=a.risk), a.cash, win_rate=a.win_rate,
                            payoff_ratio=a.payoff)
        _print(res, a.json)
        if not a.json:
            print(json.dumps({k: v for k, v in res.items() if k != "config"}, indent=2))
    elif a.cmd == "check":
        from .data import cross_check, load_bars
        bs = load_bars(a.symbol, 400, allow_synthetic=a.demo)
        print(json.dumps({"provenance": bs.provenance(), "cross_check": cross_check(a.symbol)}, indent=2))
