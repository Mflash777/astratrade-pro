"""Tests for the quant engine. Everything here runs on synthetic (random-walk) prices, so it checks the
mechanics (no look-ahead, limits respected, sane output shapes), never whether a strategy makes money."""

import os
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_astratrade.db")
os.environ["LLM_PROVIDER"] = "mock"

from backend.app.main import app  # noqa: E402
from brokers.base import ApprovalRequired, BrokerError, OrderRequest  # noqa: E402
from quant.backtest import run_backtest  # noqa: E402
from quant.data import DataUnavailable, load_bars  # noqa: E402
from quant.indicators import enrich, rsi  # noqa: E402
from quant.scenarios import MODELS, run_scenarios, size_for_loss_limit  # noqa: E402
from quant.screener import _test, screen, validate_filters  # noqa: E402
from quant.sizing import RiskConfig, kelly_risk_fraction, position_size, risk_ladder  # noqa: E402

SYMS = ["AAPL", "MSFT", "NVDA", "AMZN", "JPM", "XOM"]


# ---------- data ----------

def test_synthetic_is_refused_unless_allowed(monkeypatch):
    monkeypatch.setenv("QUANT_DATA_SOURCE", "synthetic")
    with pytest.raises(DataUnavailable):
        load_bars("AAPL", 300)
    bs = load_bars("AAPL", 300, allow_synthetic=True)
    assert bs.synthetic and bs.provenance()["source"] == "synthetic"
    assert any("SYNTHETIC" in w for w in bs.warnings)


def test_rsi_bounds_and_enrich_columns(monkeypatch):
    monkeypatch.setenv("QUANT_DATA_SOURCE", "synthetic")
    df = enrich(load_bars("MSFT", 400, allow_synthetic=True).df)
    r = rsi(df["close"], 14).dropna()
    assert ((r >= 0) & (r <= 100)).all()
    for col in ("sma200", "atr14", "rsi2", "rel_volume", "dist_52w_high_pct", "mom_12_1"):
        assert col in df.columns


# ---------- screener ----------

def test_filter_rules():
    row = pd.Series({"rsi14": 25.0, "close": 110.0, "sma200": 100.0, "perf_3m": 12.0})
    assert _test(row, "rsi14", "<30")
    assert not _test(row, "rsi14", ">30")
    assert _test(row, "perf_3m", "10..20")
    assert _test(row, "close", "above:sma200")
    assert not _test(row, "close", "below:sma200")
    with pytest.raises(ValueError):
        validate_filters({"rsi14": "around 30"})


def test_screen_preset_on_synthetic(monkeypatch):
    monkeypatch.setenv("QUANT_DATA_SOURCE", "synthetic")
    res = screen(preset="momentum_leaders", universe=SYMS, allow_synthetic=True)
    assert res["synthetic"] is True and res["universe_size"] == len(SYMS)


# ---------- sizing ----------

def test_position_size_respects_every_limit():
    cfg = RiskConfig(risk_per_trade_pct=1.0, max_position_pct=20.0)
    res = position_size(10_000, entry=100.0, stop=98.0, cfg=cfg)
    # 1% risk on a $2 stop would be 50 shares ($5,000), but the 20% position cap allows only 20.
    assert res["shares"] == 20 and res["binding_limit"] == "max_position"
    wide = position_size(10_000, entry=100.0, stop=80.0, cfg=cfg)
    assert wide["shares"] == 5  # $100 risk / $20 per share
    assert position_size(10_000, 100.0, 101.0, cfg)["shares"] == 0  # stop above entry for a long


def test_kelly_and_drawdown_throttle():
    assert kelly_risk_fraction(0.3, 1.0) < 0
    assert position_size(10_000, 100, 90, win_rate=0.3, payoff_ratio=1.0)["shares"] == 0
    normal = position_size(100_000, 100, 90)["shares"]
    throttled = position_size(100_000, 100, 90, current_drawdown_pct=12)["shares"]
    stopped = position_size(100_000, 100, 90, current_drawdown_pct=25)["shares"]
    assert throttled == normal // 2 and stopped == 0


def test_risk_ladder_more_risk_more_drawdown():
    rng = np.random.default_rng(0)
    trade_r = list(rng.choice([-1.0, 2.0], size=200, p=[0.6, 0.4]))
    res = risk_ladder(trade_r, trades_per_year=40, equity=10_000, max_drawdown_tolerance_pct=20)
    dds = [row["max_drawdown_pct"][95] for row in res["ladder"]]
    assert res["ok"] and dds == sorted(dds)
    assert risk_ladder([1.0] * 5, 10, 10_000)["ok"] is False


# ---------- backtest ----------

@pytest.fixture(scope="module")
def synth_backtest():
    os.environ["QUANT_DATA_SOURCE"] = "synthetic"
    try:
        yield run_backtest(SYMS, "rsi2_pullback", years=4, initial_equity=10_000, allow_synthetic=True)
    finally:
        os.environ.pop("QUANT_DATA_SOURCE", None)


def test_backtest_shape_and_caveats(synth_backtest):
    res = synth_backtest
    assert res["synthetic"] and res["out_of_sample"] and res["in_sample"]
    assert any("survivorship" in c.lower() for c in res["caveats"])
    assert res["final_equity"] > 0


def test_backtest_fills_happen_at_next_open_not_signal_close(synth_backtest, monkeypatch):
    """Every entry must sit near that day's open (plus slippage). Filling at the signal day's close would be look-ahead."""
    monkeypatch.setenv("QUANT_DATA_SOURCE", "synthetic")
    for t in synth_backtest["trades"][:40]:
        df = load_bars(t["symbol"], int(4 * 252) + 300, allow_synthetic=True).df  # same request as the backtest
        bar = df[df["date"] == pd.Timestamp(t["entry_date"])].iloc[0]
        assert abs(t["entry_price"] / bar["open"] - 1) < 0.01


def test_no_edge_on_random_walks(synth_backtest):
    """Random-walk prices have no exploitable pattern, so the edge's confidence interval should include zero."""
    lo, hi = synth_backtest["full_period"]["trade_stats"]["expectancy_r_95ci"]
    assert lo <= 0.05 and hi >= -0.05


# ---------- scenarios ----------

def test_scenarios_output_is_consistent(monkeypatch):
    monkeypatch.setenv("QUANT_DATA_SOURCE", "synthetic")
    res = run_scenarios("NVDA", horizon_days=21, n_paths=2000, stop=90, target=115, do_calibrate=False,
                        allow_synthetic=True, seed=1)
    assert set(res["models"]) == set(MODELS)
    assert abs(sum(res["ensemble_weights"].values()) - 1) < 1e-6
    q = res["ensemble"]["return_pct"]
    assert q[5] <= q[50] <= q[95]
    assert 0 <= res["ensemble"]["prob_up"] <= 1
    lim = size_for_loss_limit(res, equity=10_000, max_loss_pct_of_equity=2)
    assert 0 < lim["max_position_pct"] <= 100


# ---------- broker orders ----------

def test_bracket_order_validation():
    ok = OrderRequest("AAPL", "buy", qty=5, order_type="limit", limit_price=100, take_profit_price=110,
                      stop_loss_price=95, user_approved=True)
    ok.validate()
    for bad in (dict(stop_loss_price=101), dict(take_profit_price=99), dict(qty=1.5), dict(time_in_force="ioc")):
        args: dict[str, Any] = dict(symbol="AAPL", side="buy", qty=5, order_type="limit", limit_price=100, take_profit_price=110,
                    stop_loss_price=95, user_approved=True) | bad
        with pytest.raises(BrokerError):
            OrderRequest(**args).validate()
    with pytest.raises(ApprovalRequired):
        OrderRequest("AAPL", "buy", qty=5, order_type="limit", limit_price=100, stop_loss_price=95).validate()


# ---------- API ----------

@pytest.fixture(scope="module")
def client():
    from backend.app.db import engine
    engine.dispose()  # another test module may have deleted the sqlite file under a pooled connection
    with TestClient(app) as c:
        yield c
    engine.dispose()
    if os.path.exists("test_astratrade.db"):
        os.remove("test_astratrade.db")


@pytest.fixture(scope="module")
def auth(client):
    client.post("/api/auth/register", json={"email": "quant@example.com", "password": "password123"})
    r = client.post("/api/auth/login", data={"username": "quant@example.com", "password": "password123"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_api_catalog_and_size(client, auth):
    cat = client.get("/api/quant/catalog").json()
    assert cat["plays"] and cat["screener_presets"] and "not" in cat["disclaimer"].lower()
    r = client.post("/api/quant/size", json={"equity": 10_000, "entry": 100, "stop": 98}, headers=auth)
    assert r.status_code == 200 and r.json()["shares"] == 20
    assert client.post("/api/quant/size", json={"equity": 10_000, "entry": 100, "stop": 98}).status_code == 401


def test_api_refuses_to_analyse_fake_prices(client, auth, monkeypatch):
    """With no real data the API answers 503 rather than quietly analysing random numbers."""
    monkeypatch.setenv("QUANT_DATA_SOURCE", "synthetic")
    r = client.post("/api/quant/scenarios", json={"symbol": "AAPL", "n_paths": 500, "calibrate": False}, headers=auth)
    assert r.status_code == 503
    r = client.post("/api/quant/plan", json={"symbol": "AAPL", "equity": 10_000}, headers=auth)
    assert r.status_code == 503
