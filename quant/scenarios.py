"""Scenario engine: thousands of simulated market paths from several different models, side by side.

Models (each fit to the symbol's own daily log returns, using only past data):

* ``gbm``        geometric Brownian motion: constant drift and volatility (the textbook baseline)
* ``bootstrap``  stationary block bootstrap of real historical days: keeps fat tails and short-run clustering
* ``garch``      GARCH(1,1) with Student-t shocks: volatility starts from *today's* level and clusters
* ``regime``     two-state Markov regime switching (calm / stressed), fit by expectation-maximization
* ``jump``       Merton jump-diffusion: normal days plus occasional large jumps

Drift is the least reliable thing any model estimates, so every model's drift is shrunk toward a long-run
equity premium (``drift_prior`` per year, 7% by default) by ``drift_shrinkage``. Volatility and tail shape
come from the data.

The ensemble weights each model by how well it predicted the past (out-of-sample CRPS on rolling
windows it had not seen) and reports interval coverage, so you can see whether a model's "90% range"
actually held about 90% of real outcomes. Outputs are probability ranges, never one number.
"""

from __future__ import annotations

import math
from typing import Any, Callable

import numpy as np

from .data import load_bars

MODELS = ("gbm", "bootstrap", "garch", "regime", "jump")
PCTS = (5, 10, 25, 50, 75, 90, 95)


# ---------------------------------------------------------------- fitting -----------------------------------------------

def _shrunk_mu(r: np.ndarray, shrink: float, prior_annual: float) -> float:
    prior = math.log(1 + prior_annual) / 252
    return (1 - shrink) * float(r.mean()) + shrink * prior


def fit_garch(r: np.ndarray) -> dict[str, float]:
    """GARCH(1,1) with variance targeting and Student-t shocks, fit by vectorized grid-search maximum likelihood."""
    x = r - r.mean()
    var = float(x.var())
    alphas = np.linspace(0.02, 0.20, 10)
    betas = np.linspace(0.70, 0.97, 14)
    A, B = np.meshgrid(alphas, betas)
    ok = (A + B) < 0.995
    A, B = A[ok], B[ok]
    omega = var * (1 - A - B)
    h = np.full_like(A, var)
    hs = np.empty((len(x), len(A)))
    for t in range(len(x)):
        hs[t] = h
        h = omega + A * x[t] ** 2 + B * h
    best = None
    for nu in (3.5, 4.0, 5.0, 6.0, 8.0, 12.0, 30.0):
        scale = (nu - 2) / nu
        z2 = (x[:, None] ** 2) / (hs * scale)
        ll = (math.lgamma((nu + 1) / 2) - math.lgamma(nu / 2) - 0.5 * math.log(math.pi * nu)
              - 0.5 * np.log(hs * scale) - (nu + 1) / 2 * np.log1p(z2 / nu)).sum(axis=0)
        k = int(np.argmax(ll))
        if best is None or ll[k] > best[0]:
            best = (float(ll[k]), float(A[k]), float(B[k]), float(omega[k]), nu)
    assert best is not None
    _, a, b, w, nu = best
    h_last = var
    for t in range(len(x)):
        h_last = w + a * x[t] ** 2 + b * h_last
    return {"alpha": a, "beta": b, "omega": w, "nu": nu, "h_next": float(h_last), "long_run_var": var}


def fit_regime(r: np.ndarray, iters: int = 60) -> dict[str, Any]:
    """Two-state Gaussian hidden Markov model via Baum-Welch (scaled forward-backward)."""
    n = len(r)
    mu = np.array([r.mean(), r.mean()])
    sd = np.array([r.std() * 0.7, r.std() * 1.6])
    P = np.array([[0.97, 0.03], [0.06, 0.94]])
    pi = np.array([0.7, 0.3])
    for _ in range(iters):
        dens = np.exp(-0.5 * ((r[:, None] - mu) / sd) ** 2) / (sd * math.sqrt(2 * math.pi)) + 1e-300
        alpha = np.empty((n, 2))
        c = np.empty(n)
        alpha[0] = pi * dens[0]
        c[0] = alpha[0].sum()
        alpha[0] /= c[0]
        for t in range(1, n):
            alpha[t] = (alpha[t - 1] @ P) * dens[t]
            c[t] = alpha[t].sum()
            alpha[t] /= c[t]
        beta = np.ones((n, 2))
        for t in range(n - 2, -1, -1):
            beta[t] = (P @ (dens[t + 1] * beta[t + 1])) / c[t + 1]
        gamma = alpha * beta
        gamma /= gamma.sum(axis=1, keepdims=True)
        xi = (alpha[:-1, :, None] * P[None] * (dens[1:] * beta[1:])[:, None, :]) / c[1:, None, None]
        P = xi.sum(axis=0) / gamma[:-1].sum(axis=0)[:, None]
        P /= P.sum(axis=1, keepdims=True)
        w = gamma.sum(axis=0)
        mu = (gamma * r[:, None]).sum(axis=0) / w
        sd = np.sqrt((gamma * (r[:, None] - mu) ** 2).sum(axis=0) / w).clip(1e-5)
        pi = gamma[0]
    order = np.argsort(sd)  # state 0 = calm, 1 = stressed
    mu, sd, P = mu[order], sd[order], P[np.ix_(order, order)]
    last = alpha[-1][order]
    return {"mu": mu, "sd": sd, "P": P, "p_now": last / last.sum()}


def fit_jump(r: np.ndarray) -> dict[str, float]:
    med, mad = float(np.median(r)), float(np.median(np.abs(r - np.median(r)))) * 1.4826
    jumps = np.abs(r - med) > 3.5 * mad
    normal = r[~jumps]
    lam = float(jumps.mean())
    return {"sigma": float(normal.std()), "lam": lam, "jump_mu": float(r[jumps].mean()) if jumps.any() else 0.0,
            "jump_sd": float(r[jumps].std()) if jumps.sum() > 1 else float(3.5 * mad)}


# --------------------------------------------------------------- simulation ---------------------------------------------

def simulate(model: str, r: np.ndarray, horizon: int, n: int, rng: np.random.Generator, drift_shrinkage: float = 0.5,
             drift_prior: float = 0.07) -> tuple[np.ndarray, dict[str, Any]]:
    """Return an (n, horizon) array of daily log returns and the fitted parameters."""
    mu = _shrunk_mu(r, drift_shrinkage, drift_prior)
    p: dict[str, Any]
    if model == "gbm":
        s = float(r.std())
        return rng.normal(mu, s, size=(n, horizon)), {"mu_daily": mu, "sigma_daily": s}
    if model == "bootstrap":
        x = r - r.mean() + mu
        block = 10
        idx = np.empty((n, horizon), dtype=int)
        idx[:, 0] = rng.integers(0, len(x), n)
        restart = rng.random((n, horizon)) < 1 / block
        fresh = rng.integers(0, len(x), (n, horizon))
        for t in range(1, horizon):
            idx[:, t] = np.where(restart[:, t], fresh[:, t], (idx[:, t - 1] + 1) % len(x))
        return x[idx], {"mean_block_days": block, "history_days": len(x)}
    if model == "garch":
        p = fit_garch(r)
        nu = p["nu"]
        z = rng.standard_t(nu, size=(n, horizon)) * math.sqrt((nu - 2) / nu)
        out = np.empty((n, horizon))
        h = np.full(n, p["h_next"])
        for t in range(horizon):
            eps = np.sqrt(h) * z[:, t]
            out[:, t] = mu + eps
            h = p["omega"] + p["alpha"] * eps ** 2 + p["beta"] * h
        return out, {k: round(v, 6) for k, v in p.items()}
    if model == "regime":
        p = fit_regime(r)
        state = (rng.random(n) < p["p_now"][1]).astype(int)
        out = np.empty((n, horizon))
        adj = mu - float((p["mu"] * _stationary(p["P"])).sum())  # shrink drift like the others
        for t in range(horizon):
            out[:, t] = rng.normal(p["mu"][state] + adj, p["sd"][state])
            u = rng.random(n)
            state = np.where(u < p["P"][state, 1], 1, 0)
        return out, {"calm_vol_ann": round(float(p["sd"][0] * math.sqrt(252)), 4),
                     "stressed_vol_ann": round(float(p["sd"][1] * math.sqrt(252)), 4),
                     "prob_stressed_now": round(float(p["p_now"][1]), 3),
                     "stay_calm": round(float(p["P"][0, 0]), 4), "stay_stressed": round(float(p["P"][1, 1]), 4)}
    if model == "jump":
        p = fit_jump(r)
        k = rng.poisson(p["lam"], size=(n, horizon))
        jumps = rng.normal(p["jump_mu"] * k, p["jump_sd"] * np.sqrt(k))
        base_mu = mu - p["lam"] * p["jump_mu"]
        return rng.normal(base_mu, p["sigma"], size=(n, horizon)) + jumps, {k2: round(v, 6) for k2, v in p.items()}
    raise ValueError(f"Unknown model {model!r}; choose from {', '.join(MODELS)}")


def _stationary(P: np.ndarray) -> np.ndarray:
    p1 = P[0, 1] / (P[0, 1] + P[1, 0])
    return np.array([1 - p1, p1])


def _crps(samples: np.ndarray, y: float) -> float:
    s = np.sort(samples)
    n = len(s)
    term1 = np.abs(s - y).mean()
    term2 = (2 * np.arange(1, n + 1) - n - 1) @ s / (n * n)  # = 0.5 * E|X - X'|
    return float(term1 - term2)


def calibrate(r: np.ndarray, horizon: int, models: tuple[str, ...] = MODELS, windows: int = 16, n: int = 1500,
              min_history: int = 500, seed: int = 3, **kw: Any) -> dict[str, Any]:
    """Walk forward through history: fit on the past, forecast the next ``horizon`` days, score against what happened."""
    rng = np.random.default_rng(seed)
    starts = list(range(min_history, len(r) - horizon, max(horizon, (len(r) - horizon - min_history) // windows or 1)))[-windows:]
    scores: dict[str, list[float]] = {m: [] for m in models}
    cover: dict[str, list[bool]] = {m: [] for m in models}
    for s0 in starts:
        past, realized = r[:s0], float(r[s0:s0 + horizon].sum())
        for m in models:
            try:
                paths, _ = simulate(m, past[-1000:], horizon, n, rng, **kw)
            except Exception:
                continue
            tot = paths.sum(axis=1)
            scores[m].append(_crps(tot, realized))
            lo, hi = np.percentile(tot, [5, 95])
            cover[m].append(lo <= realized <= hi)
    out = {}
    for m in models:
        if scores[m]:
            out[m] = {"crps": round(float(np.mean(scores[m])), 5), "coverage_90": round(float(np.mean(cover[m])), 3),
                      "windows": len(scores[m])}
    return out


def _summary(paths_log: np.ndarray, price: float, stop: float | None, target: float | None,
             target_return_pct: float | None) -> dict[str, Any]:
    cum = np.cumsum(paths_log, axis=1)
    total = cum[:, -1]
    ret = (np.exp(total) - 1) * 100
    prices = price * np.exp(total)
    running_max = np.maximum.accumulate(np.concatenate([np.zeros((len(cum), 1)), cum], axis=1), axis=1)[:, 1:]
    mdd = (np.exp(cum - running_max) - 1).min(axis=1) * 100
    hist, edges = np.histogram(ret, bins=60)
    # densest 50% range: shortest interval containing half the outcomes
    srt = np.sort(ret)
    k = len(srt) // 2
    widths = srt[k:] - srt[: len(srt) - k]
    j = int(np.argmin(widths))
    var95 = float(np.percentile(ret, 5))
    out: dict[str, Any] = {
        "return_pct": {p: round(float(np.percentile(ret, p)), 2) for p in PCTS},
        "price": {p: round(float(np.percentile(prices, p)), 2) for p in PCTS},
        "expected_return_pct": round(float(ret.mean()), 2),
        "most_likely_range_pct": [round(float(srt[j]), 2), round(float(srt[j + k]), 2)],
        "most_likely_return_pct": round(float((edges[np.argmax(hist)] + edges[np.argmax(hist) + 1]) / 2), 2),
        "prob_up": round(float((ret > 0).mean()), 3),
        "prob_down_10pct": round(float((ret < -10).mean()), 3),
        "var_95_pct": round(var95, 2), "cvar_95_pct": round(float(ret[ret <= var95].mean()), 2),
        "max_drawdown_median_pct": round(float(np.median(mdd)), 2), "max_drawdown_p95_pct": round(float(np.percentile(mdd, 5)), 2),
    }
    if target_return_pct is not None:
        out["prob_beat_target"] = round(float((ret >= target_return_pct).mean()), 3)
    if stop is not None or target is not None:
        lp = math.log(price)
        level = lp + cum
        n_days = level.shape[1]
        hit_stop = np.argmax(level <= math.log(stop), axis=1) if stop else np.zeros(len(level), int)
        stop_any = (level <= math.log(stop)).any(axis=1) if stop else np.zeros(len(level), bool)
        hit_tgt = np.argmax(level >= math.log(target), axis=1) if target else np.zeros(len(level), int)
        tgt_any = (level >= math.log(target)).any(axis=1) if target else np.zeros(len(level), bool)
        hs = np.where(stop_any, hit_stop, n_days + 1)
        ht = np.where(tgt_any, hit_tgt, n_days + 1)
        out["prob_target_before_stop"] = round(float((ht < hs).mean()), 3)
        out["prob_stop_before_target"] = round(float((hs < ht).mean()), 3)
        out["prob_neither_in_horizon"] = round(float(((hs > n_days) & (ht > n_days)).mean()), 3)
    return out


def run_scenarios(symbol: str, horizon_days: int = 21, n_paths: int = 10_000, models: tuple[str, ...] = MODELS,
                  history_years: float = 5, stop: float | None = None, target: float | None = None,
                  target_return_pct: float | None = None, drift_shrinkage: float = 0.5, drift_prior: float = 0.07,
                  do_calibrate: bool = True, allow_synthetic: bool = False, seed: int = 42) -> dict[str, Any]:
    bs = load_bars(symbol, int(history_years * 252) + 5, allow_synthetic=allow_synthetic)
    close = bs.df["close"].to_numpy(float)
    r = np.diff(np.log(close))
    price = float(close[-1])
    rng = np.random.default_rng(seed)
    per_model, all_paths, params = {}, {}, {}
    for m in models:
        paths, p = simulate(m, r[-1260:], horizon_days, n_paths, rng, drift_shrinkage=drift_shrinkage, drift_prior=drift_prior)
        all_paths[m], params[m] = paths, p
        per_model[m] = _summary(paths, price, stop, target, target_return_pct)
    calib = calibrate(r, horizon_days, models, drift_shrinkage=drift_shrinkage, drift_prior=drift_prior) if do_calibrate and len(r) > 600 else {}
    if calib:
        inv = {m: 1 / max(calib[m]["crps"], 1e-9) for m in models if m in calib}
        tot = sum(inv.values())
        weights = {m: inv.get(m, 0) / tot for m in models}
    else:
        weights = {m: 1 / len(models) for m in models}
    counts = {m: int(round(weights[m] * n_paths)) for m in models}
    ens = np.concatenate([all_paths[m][: counts[m]] for m in models if counts[m] > 0], axis=0)
    ensemble = _summary(ens, price, stop, target, target_return_pct)
    spread = [per_model[m]["return_pct"][50] for m in models]
    return {
        "symbol": bs.symbol, "price": round(price, 2), "as_of": bs.as_of, "horizon_days": horizon_days,
        "paths_per_model": n_paths, "total_paths": n_paths * len(models), "models": per_model, "ensemble": ensemble,
        "ensemble_weights": {m: round(w, 3) for m, w in weights.items()}, "calibration": calib, "parameters": params,
        "model_disagreement_pct": round(float(max(spread) - min(spread)), 2),
        "assumptions": {"drift_shrinkage": drift_shrinkage, "drift_prior_annual": drift_prior,
                        "history_days": int(len(r)), "fit_window_days": int(min(len(r), 1260))},
        "data": bs.provenance(), "synthetic": bs.synthetic,
        "how_to_read": ("Ranges are probabilities across simulated futures, not predictions. 'calibration.coverage_90' shows how "
                        "often each model's 90% range actually contained the real outcome in past windows it had not seen "
                        "(close to 0.90 is good). Big disagreement between models means low confidence."),
    }


def portfolio_scenarios(weights: dict[str, float], horizon_days: int = 21, n_paths: int = 10_000, equity: float = 10_000.0,
                        history_years: float = 5, allow_synthetic: bool = False, seed: int = 9) -> dict[str, Any]:
    """Joint block bootstrap across holdings on the same historical days, so correlations (and crashes that hit
    everything at once) are preserved. ``weights`` are fractions of equity per symbol; the rest is cash."""
    import pandas as pd
    closes = {}
    for s in weights:
        bs = load_bars(s, int(history_years * 252) + 5, allow_synthetic=allow_synthetic)
        closes[s.upper()] = bs.df.set_index("date")["close"]
    df = pd.DataFrame(closes).dropna()
    rets = np.log(df).diff().dropna().to_numpy()
    w = np.array([weights[s] if s in weights else weights[s.lower()] for s in df.columns])
    rng = np.random.default_rng(seed)
    T = len(rets)
    idx = np.empty((n_paths, horizon_days), dtype=int)
    idx[:, 0] = rng.integers(0, T, n_paths)
    restart = rng.random((n_paths, horizon_days)) < 0.1
    fresh = rng.integers(0, T, (n_paths, horizon_days))
    for t in range(1, horizon_days):
        idx[:, t] = np.where(restart[:, t], fresh[:, t], (idx[:, t - 1] + 1) % T)
    asset_growth = np.exp(rets[idx].sum(axis=1))  # (n, k), buy and hold over the horizon
    port = (asset_growth * w).sum(axis=1) + (1 - w.sum())
    ret = (port - 1) * 100
    var95 = float(np.percentile(ret, 5))
    return {"weights": {s: float(x) for s, x in zip(df.columns, w, strict=True)}, "cash_weight": round(float(1 - w.sum()), 4),
            "horizon_days": horizon_days, "paths": n_paths, "history_days": int(T),
            "return_pct": {p: round(float(np.percentile(ret, p)), 2) for p in PCTS},
            "dollar_pnl": {p: round(float(np.percentile(ret, p) / 100 * equity), 2) for p in PCTS},
            "prob_loss": round(float((ret < 0).mean()), 3), "var_95_pct": round(var95, 2),
            "cvar_95_pct": round(float(ret[ret <= var95].mean()), 2),
            "correlation": pd.DataFrame(rets, columns=df.columns).corr().round(3).to_dict()}


def size_for_loss_limit(result: dict[str, Any], equity: float, max_loss_pct_of_equity: float, model: str = "ensemble") -> dict[str, Any]:
    """Largest position (as % of equity) whose 95% CVaR loss over the horizon stays within the loss limit.
    Ties the scenario engine to position sizing for trades without a hard stop."""
    block = result["ensemble"] if model == "ensemble" else result["models"][model]
    cvar = -block["cvar_95_pct"]
    if cvar <= 0:
        return {"max_position_pct": 100.0, "reason": "simulated tail loss is not negative"}
    pct = min(100.0, max_loss_pct_of_equity / cvar * 100)
    return {"max_position_pct": round(pct, 2), "max_position_dollars": round(equity * pct / 100, 2),
            "cvar_95_pct": block["cvar_95_pct"], "horizon_days": result["horizon_days"],
            "reason": f"in the worst 5% of simulated {result['horizon_days']}-day outcomes the stock falls {cvar:.1f}% on average; "
                      f"a {pct:.1f}% position keeps that loss near {max_loss_pct_of_equity}% of your account"}


SCENARIO_FUNCS: dict[str, Callable[..., Any]] = {"single": run_scenarios, "portfolio": portfolio_scenarios}
