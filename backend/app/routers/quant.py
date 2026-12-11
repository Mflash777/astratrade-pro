"""Quant engine endpoints: screener, plays, sizing, backtests, scenarios and full trade plans.

Research only. Creating a plan as a pending order uses the same approval flow as the Council
(``POST /api/brokers/orders`` with the returned token), and Alpaca stays on paper trading by default.
"""

from __future__ import annotations

import json
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from brokers import BrokerError, get_broker
from quant import DISCLAIMER
from quant.backtest import CostModel, run_backtest
from quant.data import DataUnavailable, cross_check, load_bars
from quant.plays import PLAYS
from quant.scenarios import MODELS, portfolio_scenarios, run_scenarios, size_for_loss_limit
from quant.screener import DEFAULT_UNIVERSE, PRESETS, screen
from quant.sizing import RiskConfig, position_size, risk_ladder
from quant.trade_plan import build_plan, play_edge

from ..audit import audit
from ..auth import get_current_user
from ..db import TradeRecommendation, User, get_db

router = APIRouter(prefix="/api/quant", tags=["quant"])


def _guard(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except DataUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class RiskIn(BaseModel):
    risk_per_trade_pct: float = Field(default=1.0, gt=0, le=5)
    max_position_pct: float = Field(default=20.0, gt=0, le=100)
    max_portfolio_heat_pct: float = Field(default=6.0, gt=0, le=30)
    max_positions: int = Field(default=8, ge=1, le=50)
    kelly_fraction: float = Field(default=0.25, ge=0, le=1)
    min_cash_reserve_pct: float = Field(default=5.0, ge=0, le=100)
    fractional_shares: bool = False

    def cfg(self) -> RiskConfig:
        return RiskConfig(**self.model_dump())


@router.get("/catalog")
def catalog() -> dict:
    return {"disclaimer": DISCLAIMER,
            "screener_presets": {k: {"label": v["label"], "filters": v["filters"]} for k, v in PRESETS.items()},
            "plays": [p.info() for p in PLAYS.values()], "scenario_models": list(MODELS),
            "default_universe": DEFAULT_UNIVERSE}


@router.get("/data-check/{symbol}")
def data_check(symbol: str, user: User = Depends(get_current_user)) -> dict:
    bs = _guard(load_bars, symbol, 400)
    return {"provenance": bs.provenance(), "cross_check": cross_check(symbol)}


class ScreenIn(BaseModel):
    preset: str | None = None
    filters: dict[str, str] | None = None
    universe: list[str] | None = None
    sort: str | None = None
    ascending: bool | None = None
    limit: int = Field(25, ge=1, le=200)


@router.post("/screen")
def run_screen(body: ScreenIn, user: User = Depends(get_current_user)) -> dict:
    return _guard(screen, body.filters, body.preset, body.universe, body.sort, body.ascending, body.limit)


class SizeIn(BaseModel):
    equity: float = Field(..., gt=0)
    entry: float = Field(..., gt=0)
    stop: float = Field(..., gt=0)
    cash: float | None = None
    open_risk_pct: float = 0.0
    drawdown_pct: float = 0.0
    win_rate: float | None = Field(None, ge=0, le=1)
    payoff_ratio: float | None = Field(None, gt=0)
    avg_dollar_volume: float | None = None
    risk: RiskIn = Field(default_factory=RiskIn)


@router.post("/size")
def size(body: SizeIn, user: User = Depends(get_current_user)) -> dict:
    return position_size(body.equity, body.entry, body.stop, body.risk.cfg(), body.cash, body.open_risk_pct, body.drawdown_pct,
                         body.win_rate, body.payoff_ratio, body.avg_dollar_volume)


class BacktestIn(BaseModel):
    play: str = "rsi2_pullback"
    symbols: list[str] | None = None
    years: float = Field(5, ge=1, le=20)
    initial_equity: float = Field(10_000, gt=0)
    oos_fraction: float = Field(0.4, ge=0, lt=1)
    risk: RiskIn = Field(default_factory=RiskIn)
    half_spread_bps: float = 2.0
    include_trades: bool = False


@router.post("/backtest")
def backtest(body: BacktestIn, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    res = _guard(run_backtest, body.symbols or DEFAULT_UNIVERSE[:40], body.play, body.years, body.initial_equity, body.risk.cfg(),
                 CostModel(half_spread_bps=body.half_spread_bps), body.oos_fraction)
    if not body.include_trades:
        res["trades"] = res["trades"][-50:]
    audit(db, "quant.backtest", f"play:{body.play}", {"symbols": len(res["symbols"]), "final_equity": res["final_equity"]},
          user_id=user.id, request=request)
    return res


class LadderIn(BaseModel):
    play: str = "rsi2_pullback"
    equity: float = Field(10_000, gt=0)
    max_drawdown_tolerance_pct: float = Field(20, gt=0, le=90)
    target_return_pct: float | None = None


@router.post("/risk-ladder")
def ladder(body: LadderIn, user: User = Depends(get_current_user)) -> dict:
    edge = _guard(play_edge, body.play)
    return {"play": body.play, "synthetic": edge["synthetic"],
            **risk_ladder(edge["trade_r"], edge["full"].get("trades_per_year") or 10, body.equity, body.max_drawdown_tolerance_pct,
                          body.target_return_pct)}


class ScenarioIn(BaseModel):
    symbol: str = Field(..., max_length=8)
    horizon_days: int = Field(21, ge=1, le=504)
    n_paths: int = Field(10_000, ge=500, le=50_000)
    models: list[str] | None = None
    stop: float | None = None
    target: float | None = None
    target_return_pct: float | None = None
    drift_shrinkage: float = Field(0.5, ge=0, le=1)
    calibrate: bool = True
    equity: float | None = None
    max_loss_pct_of_equity: float | None = Field(None, gt=0, le=100)


@router.post("/scenarios")
def scenarios(body: ScenarioIn, user: User = Depends(get_current_user)) -> dict:
    models = tuple(body.models) if body.models else MODELS
    res = _guard(run_scenarios, body.symbol, body.horizon_days, body.n_paths, models, 5, body.stop, body.target,
                 body.target_return_pct, body.drift_shrinkage, 0.07, body.calibrate)
    if body.equity and body.max_loss_pct_of_equity:
        res["position_limit"] = size_for_loss_limit(res, body.equity, body.max_loss_pct_of_equity)
    return res


class PortfolioScenarioIn(BaseModel):
    weights: dict[str, float]
    horizon_days: int = Field(21, ge=1, le=504)
    n_paths: int = Field(10_000, ge=500, le=50_000)
    equity: float = Field(10_000, gt=0)


@router.post("/scenarios/portfolio")
def portfolio(body: PortfolioScenarioIn, user: User = Depends(get_current_user)) -> dict:
    if sum(body.weights.values()) > 1.0001 or any(w < 0 for w in body.weights.values()):
        raise HTTPException(400, "weights must be non-negative and sum to at most 1 (the rest is cash)")
    return _guard(portfolio_scenarios, body.weights, body.horizon_days, body.n_paths, body.equity)


class PlanIn(BaseModel):
    symbol: str = Field(..., max_length=8)
    play: str | None = None
    equity: float | None = Field(None, gt=0, description="Leave empty to read equity and cash from the connected broker")
    cash: float | None = None
    broker: str | None = None
    risk: RiskIn = Field(default_factory=RiskIn)
    n_paths: int = Field(5000, ge=500, le=20_000)
    create_pending_order: bool = False


@router.post("/plan")
def plan(body: PlanIn, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    equity, cash, open_risk, dd, acct_src = body.equity, body.cash, 0.0, 0.0, "request"
    if equity is None:
        try:
            broker = get_broker(body.broker)
            acct = broker.get_account()
            equity, cash, acct_src = acct.equity, acct.cash, f"{broker.name}{' (paper)' if acct.paper else ' (LIVE)'}"
        except BrokerError as exc:
            raise HTTPException(400, f"Pass 'equity' or connect a broker: {exc}") from exc
    result = _guard(build_plan, body.symbol, body.play, equity, cash, body.risk.cfg(), open_risk, dd, body.n_paths)
    result["account"] = {"equity": equity, "cash": cash, "source": acct_src}
    result["disclaimer"] = DISCLAIMER
    if body.create_pending_order:
        order = result.get("proposed_order")
        if not order:
            raise HTTPException(409, f"No order to create: verdict {result['verdict']}")
        if result.get("synthetic"):
            raise HTTPException(409, "Refusing to create an order from synthetic data")
        rec = TradeRecommendation(user_id=user.id, token=secrets.token_urlsafe(24), symbol=order["symbol"], side="buy",
                                  qty=order["qty"], order_type="limit", limit_price=order["limit_price"],
                                  take_profit_price=order["take_profit_price"], stop_loss_price=order["stop_loss_price"],
                                  rationale=f"{result['play']['label']} | verdict {result['verdict']} | " + " ".join(result["reasons"]),
                                  plan_json=json.dumps(result, default=str))
        db.add(rec)
        db.commit()
        db.refresh(rec)
        audit(db, "trade.recommended", f"recommendation:{rec.id}", {"symbol": rec.symbol, "qty": rec.qty, "source": "quant.plan"},
              user_id=user.id, request=request)
        result["pending_order"] = {"id": rec.id, "token": rec.token, "status": rec.status,
                                   "message": "Review it, then POST /api/brokers/orders with this token and approve=true. "
                                              "Nothing has been sent to the broker."}
    return result
