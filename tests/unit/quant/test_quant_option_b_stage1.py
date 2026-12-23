"""QAC-1229 Stage 1: Option B causal infrastructure, Quant light extensions and G07 tests."""
from __future__ import annotations

import types
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from modules.quant.native.signal_engine import SignalCodeData, SignalPanel
from modules.quant.native.signal_engine import generators as GEN
from modules.quant.native.strategy_engine.clock import ClockEngine
from modules.quant.native.strategy_engine.market_data import build_market_data
from modules.quant.native.strategy_engine.types import EngineConfig, InstrumentSpec
from scripts import quant_multifactor_lib as LIB
from scripts import quant_option_b_lib as OPT

DAY_MS = 86_400_000
DAY_NS = 86_400_000_000_000


def _ms(ts: str) -> int:
    return int(pd.Timestamp(ts, tz="UTC").value // 1_000_000)


def _make_panel(n_days: int = 320, n_cols: int = 10, seed: int = 20261223) -> SignalPanel:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-01-02", periods=n_days, tz="UTC")
    labels = dates.as_unit("ms").asi8
    opens = labels + 9 * 3_600_000
    closes = labels + 15 * 3_600_000
    cols = [f"S{i:02d}" for i in range(n_cols)]
    rets = rng.normal(0.0003, 0.016, (n_days, n_cols))
    close = 20.0 * np.exp(np.cumsum(rets, axis=0))
    open_ = close * np.exp(rng.normal(0.0, 0.004, (n_days, n_cols)))
    high = np.maximum(open_, close) * 1.012
    low = np.minimum(open_, close) * 0.988
    volume = np.exp(rng.normal(12.5, 0.35, (n_days, n_cols)))
    turnover = close * volume * rng.uniform(0.7, 1.3, (n_days, n_cols))
    fields = {
        "open": open_, "high": high, "low": low, "close": close, "volume": volume,
        "raw_open": open_.copy(), "raw_high": high.copy(), "raw_low": low.copy(),
        "raw_close": close.copy(), "raw_volume": volume.copy(), "turnover": turnover,
        "mp": np.ones((n_days, n_cols)), "mv": np.ones((n_days, n_cols)),
    }
    member = np.ones((n_days, n_cols), dtype=bool)
    member[-20:, 0] = False  # one non-member tail to verify masking
    instruments = [{
        "instrumentId": f"CN:{c}", "column": c, "displaySymbol": c,
        "assetClass": "equity", "calendarId": "XSHG",
    } for c in cols]
    info = {"timeframe": "1d", "annualization": 252, "instruments": instruments}
    industry = pd.DataFrame(
        np.tile(np.array([["Tech", "Fin", "Energy"][j % 3] for j in range(n_cols)]), (n_days, 1)),
        index=dates, columns=cols,
    )
    shares = np.tile(np.linspace(1e8, 5e8, n_cols), (n_days, 1)).astype(np.float64)
    financials: dict[str, list[dict]] = {}
    for j, col in enumerate(cols):
        rows: list[dict] = []
        for year in range(2021, 2025):
            for month, day in ((3, 31), (6, 30), (9, 30), (12, 31)):
                end = pd.Timestamp(f"{year}-{month:02d}-{day:02d}", tz="UTC")
                pe = int(end.value // 1_000_000)
                known = pe + 30 * DAY_MS
                kind = {3: "Q1", 6: "H1", 9: "9M", 12: "FY"}[month]
                vals = {
                    "PARENT_NETPROFIT_TTM": 2.0 + j * 0.1,
                    "PARENT_NETPROFIT": 1.5 + j * 0.05,
                    "MGJYXJJE_TTM": 1.0 + j * 0.02,
                    "BASIC_EPS_TTM": 0.5 + j * 0.01,
                    "BPS": 8.0 + j * 0.1,
                    "YOYNI": 10.0 + j * 0.5,
                    "WEIGHTAVG_ROE_TTM": 5.0 + j * 0.2,
                    "YOYOR": 8.0 + j * 0.3,
                }
                for metric, value in vals.items():
                    rows.append({
                        "metric": "em:" + metric, "periodEnd": pe, "periodKind": kind,
                        "value": float(value), "knownAt": int(known),
                    })
        financials[col] = rows
    st = pd.DataFrame(False, index=dates, columns=cols, dtype="boolean")
    st.iloc[-5:, 1] = True  # known ST at tail
    panel = SignalPanel(
        labels=labels, columns=cols, fields=fields, member=member, info=info,
        industry=industry, shares=shares, financials=financials, st=st,
        open_times=opens, close_times=closes, adjustment="raw",
        listed_ms=[int(labels[0]) - 100 * DAY_MS] * n_cols,
        delisted_ms=[None] * n_cols,
    )
    panel.corporate_actions = {}
    return panel


# ── 1. Quant light extensions: elasticnet + lightgbm reg_alpha passthrough & purge ───────────

def test_tabular_ml_elasticnet_and_lightgbm_reg_alpha_passthrough_and_purge(monkeypatch):
    panel = _make_panel(n_days=160, n_cols=6, seed=5)
    t_len, n_cols = panel.shape
    elig = np.ones((t_len, n_cols), dtype=bool)
    decisions = panel.close_times.copy()
    settlement = panel.close_times + 20 * DAY_MS
    rng = np.random.default_rng(11)
    features = {f"F{i}": rng.normal(size=(t_len, n_cols)) for i in range(3)}
    target = rng.normal(size=(t_len, n_cols))

    calls: list[tuple[str, dict]] = []
    original = GEN._fit_tabular_estimator

    def spy_fit(algorithm, x_train, y_train, x_val=None, y_val=None, hyperparams=None, seed=42):
        calls.append((str(algorithm), dict(hyperparams or {})))
        return original(algorithm, x_train, y_train, x_val, y_val, hyperparams=hyperparams, seed=seed)

    monkeypatch.setattr(GEN, "_fit_tabular_estimator", spy_fit)

    hp_en = {"alpha": 0.05, "l1_ratio": 0.5, "max_iter": 500}
    en_result = GEN.generate_tabular_ml(
        panel, target, decisions, settlement, elig,
        algorithm="elasticnet", feature_set="none", library_features=features,
        train_bars=60, val_bars=20, test_bars=20, hyperparams=hp_en, seed=42,
    )
    assert en_result["algorithm"] == "elasticnet"
    assert any(a == "elasticnet" and hp == hp_en for a, hp in calls)
    assert en_result["windows"], "expected leak-free rolling windows"
    for window in en_result["windows"]:
        assert window["trainMaxSettlement"] <= window["testFirstDecision"]
        assert window["valEnd"] is None or window["trainMaxSettlement"] <= window["testFirstDecision"]
    for spec in en_result["splits"]:
        GEN.assert_no_split_leakage(spec, decisions, settlement)
    assert np.isfinite(en_result["signal"]).any()
    assert {r["feature"] for r in en_result["featureImportance"]} == set(features)

    calls.clear()
    hp_lgb = {"n_estimators": 10, "num_leaves": 7, "min_child_samples": 5,
              "max_depth": 3, "reg_lambda": 5.0, "reg_alpha": 1.5, "n_jobs": 1}
    lgb_result = GEN.generate_tabular_ml(
        panel, target, decisions, settlement, elig,
        algorithm="lightgbm", feature_set="none", library_features=features,
        train_bars=60, val_bars=20, test_bars=20, hyperparams=hp_lgb, seed=42,
    )
    assert any(a == "lightgbm" and hp.get("reg_alpha") == 1.5 for a, hp in calls)
    assert lgb_result["windows"]
    for window in lgb_result["windows"]:
        assert window["trainMaxSettlement"] <= window["testFirstDecision"]
    for spec in lgb_result["splits"]:
        GEN.assert_no_split_leakage(spec, decisions, settlement)
    assert np.isfinite(lgb_result["signal"]).any()


def test_fit_tabular_estimator_elasticnet_and_lightgbm_hyperparam_contract(monkeypatch):
    x = np.random.default_rng(0).normal(size=(40, 3))
    y = np.random.default_rng(1).normal(size=40)
    captured: dict[str, object] = {}

    import sklearn.linear_model as slm

    real_en = slm.ElasticNet

    class SpyElasticNet(real_en):
        def __init__(self, **kwargs):
            captured.update(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(slm, "ElasticNet", SpyElasticNet)
    model, imp = GEN._fit_tabular_estimator(
        "elasticnet", x, y, hyperparams={"alpha": 0.03, "l1_ratio": 0.4, "max_iter": 1234}, seed=7,
    )
    assert isinstance(model, SpyElasticNet)
    assert captured == {"alpha": 0.03, "l1_ratio": 0.4, "max_iter": 1234}
    assert np.allclose(imp, np.abs(model.coef_))

    captured.clear()

    class FakeLGBM:
        feature_importances_ = np.array([0.5, 0.3, 0.2])

        def __init__(self, **params):
            captured.update(params)

        def fit(self, x_train, y_train, **kwargs):
            captured["fit_kwargs"] = dict(kwargs)
            return self

    fake = types.ModuleType("lightgbm")
    fake.LGBMRegressor = FakeLGBM

    def fake_early_stopping(rounds, verbose=False):
        captured["early_stopping_rounds"] = int(rounds)
        captured["early_stopping_verbose"] = verbose
        return lambda *args, **kwargs: None

    fake.early_stopping = fake_early_stopping
    monkeypatch.setitem(__import__("sys").modules, "lightgbm", fake)
    model2, imp2 = GEN._fit_tabular_estimator(
        "lightgbm", x, y, hyperparams={"max_depth": 3, "reg_lambda": 5.0, "reg_alpha": 1.0}, seed=9,
    )
    assert isinstance(model2, FakeLGBM)
    assert captured["max_depth"] == 3 and captured["reg_lambda"] == 5.0 and captured["reg_alpha"] == 1.0
    assert "early_stopping_rounds" not in captured
    captured.clear()
    GEN._fit_tabular_estimator("lightgbm", x, y, hyperparams={"num_leaves": 7}, seed=9)
    assert "reg_alpha" not in captured and "reg_lambda" not in captured and "max_depth" not in captured

    # Optional early_stopping_rounds passthrough (default stays 15) when validation data is supplied.
    captured.clear()
    GEN._fit_tabular_estimator(
        "lightgbm", x, y, x_val=x[:8], y_val=y[:8],
        hyperparams={"early_stopping_rounds": 20}, seed=9,
    )
    assert captured["early_stopping_rounds"] == 20
    assert captured["fit_kwargs"].get("callbacks")
    captured.clear()
    GEN._fit_tabular_estimator("lightgbm", x, y, x_val=x[:8], y_val=y[:8], hyperparams={}, seed=9)
    assert captured["early_stopping_rounds"] == 15


# ── 2. A4 & SLOW_V2 numeric correctness + G07 perturbation ──────────────────────────────────

def _manual_a4_row(panel: SignalPanel, bar_index: int, mask: np.ndarray) -> np.ndarray:
    v = LIB._view(panel)
    close = v.close
    ret = (close / close.shift(1) - 1.0).replace([np.inf, -np.inf], np.nan)
    mom = (close.shift(20) / close.shift(250) - 1.0).replace([np.inf, -np.inf], np.nan)
    up = ret.gt(0.0).astype(float).where(np.isfinite(ret))
    pos = up.rolling(230, min_periods=115).mean().shift(20)
    raw = (mom * pos).to_numpy(dtype=float)[bar_index].copy()
    m = mask[bar_index]
    raw = np.where(m & np.isfinite(raw), raw, np.nan)
    med = np.nanmedian(raw)
    mad = np.nanmedian(np.abs(raw - med))
    lim = 3.0 * 1.4826 * mad
    raw = np.where(np.isfinite(raw), np.clip(raw, med - lim, med + lim), np.nan)
    mu = np.nanmean(raw)
    sd = np.nanstd(raw, ddof=1)
    z = np.where(np.isfinite(raw), (raw - mu) / sd if sd > 0 else 0.0, np.nan)
    raw_close = panel.fields["raw_close"][bar_index]
    size = np.where((raw_close > 0) & (panel.shares[bar_index] > 0),
                    raw_close * panel.shares[bar_index], np.nan)
    log_size = np.log(size)
    labels = panel.industry.iloc[bar_index].to_numpy(dtype=object)
    valid = m & np.isfinite(z) & np.isfinite(log_size)
    # Independent OLS residual on industry dummies + log(size) + intercept.
    uniq = sorted({str(x) for x in labels[valid]})
    cols = [np.ones(int(valid.sum()))]
    for u in uniq[1:]:
        cols.append(np.array([1.0 if str(x) == u else 0.0 for x in labels[valid]]))
    cols.append(log_size[valid])
    design = np.column_stack(cols)
    coef, *_ = np.linalg.lstsq(design, z[valid], rcond=None)
    resid = z[valid] - design @ coef
    out = np.full(z.shape, np.nan)
    out[valid] = resid
    return out


def test_a4_and_slow_v2_numeric_and_g07_bit_exact():
    panel = _make_panel(n_days=320, n_cols=10, seed=9)
    panel_300 = _make_panel(n_days=320, n_cols=8, seed=19)
    mask = LIB._view(panel).member.copy()
    a4 = OPT.compute_a4_frog_pan_score(panel)
    assert a4.shape == panel.shape
    assert np.isfinite(a4.iloc[-30]).any()
    expected = _manual_a4_row(panel, len(panel.dates) - 30, mask)
    got = a4.iloc[len(panel.dates) - 30].to_numpy(dtype=float)
    both = np.isfinite(expected) & np.isfinite(got)
    assert both.sum() >= 5
    assert np.allclose(got[both], expected[both], atol=1e-10, rtol=0)

    slow = OPT.compute_slow_v2_factors(panel)
    assert set(slow["factors"]) == set(OPT.SLOW_V2_NAMES)
    assert slow["hardFilter"] is not None
    v = LIB._view(panel)
    row = len(panel.dates) - 30
    # Pure price/volume slow factors against independent pandas definitions at one row.
    close = v.close
    high = v.high
    amount = v.amount
    ret = (close / close.shift(1) - 1.0).replace([np.inf, -np.inf], np.nan)
    exp_high52 = (close / high.rolling(250, min_periods=125).max()).ewm(span=20, adjust=False, min_periods=1).mean()
    mom = close.shift(20) / close.shift(250) - 1.0
    vol = ret.rolling(230, min_periods=115).std(ddof=1).shift(20)
    exp_mom = mom / vol
    exp_turn = -np.log(amount.rolling(60, min_periods=60).mean() / amount.rolling(240, min_periods=120).mean())
    exp_skew = -ret.rolling(120, min_periods=80).skew()
    for name, exp in (
        ("S_HIGH52_SMOOTH", exp_high52),
        ("S_MOM_12_1", exp_mom),
        ("S_TURN_TREND", exp_turn),
        ("S_SKEW_120", exp_skew),
    ):
        a = slow["factors"][name].iloc[row].to_numpy(dtype=float)
        b = exp.iloc[row].to_numpy(dtype=float)
        ok = np.isfinite(a)
        member_row = mask[row]
        ok &= member_row
        assert ok.sum() >= 5, name
        assert np.allclose(a[ok], b[ok], atol=1e-10, rtol=1e-10), name

    # S_IND_MOM_SLOW manual check on the same row.
    r120 = (close / close.shift(120) - 1.0).to_numpy(dtype=float)
    r240 = (close / close.shift(240) - 1.0).to_numpy(dtype=float)
    mixed = 0.5 * r120[row] + 0.5 * r240[row]
    labels = panel.industry.iloc[row].to_numpy(dtype=object)
    valid = mask[row] & np.isfinite(mixed)
    manual = np.full(len(mixed), np.nan)
    mkt = np.mean(mixed[valid])
    for j in range(len(mixed)):
        if not valid[j]:
            continue
        peers = [mixed[k] for k in range(len(mixed)) if valid[k] and k != j and labels[k] == labels[j]]
        if peers:
            manual[j] = float(np.mean(peers)) - mkt
    got_ind = slow["factors"]["S_IND_MOM_SLOW"].iloc[row].to_numpy(dtype=float)
    ok_ind = valid & np.isfinite(got_ind) & np.isfinite(manual)
    assert ok_ind.sum() >= 5
    assert np.allclose(got_ind[ok_ind], manual[ok_ind], atol=1e-10, rtol=1e-10)

    # S_IVOL_120 manual last-120 causal rolling OLS residual std (negative) for one column.
    ret_arr = (close / close.shift(1) - 1.0).replace([np.inf, -np.inf], np.nan).to_numpy(dtype=float)
    j = 2
    start = row - 119
    y = ret_arr[start:row + 1, j]
    pool = np.array([
        np.mean(ret_arr[t, mask[t] & np.isfinite(ret_arr[t])]) if (mask[t] & np.isfinite(ret_arr[t])).any() else np.nan
        for t in range(start, row + 1)
    ])
    ok_t = np.isfinite(y) & np.isfinite(pool)
    design = np.column_stack([np.ones(int(ok_t.sum())), pool[ok_t]])
    coef, *_ = np.linalg.lstsq(design, y[ok_t], rcond=None)
    resid = y[ok_t] - design @ coef
    manual_ivol = -float(np.sqrt(np.sum(resid ** 2) / (int(ok_t.sum()) - 2)))
    got_ivol = float(slow["factors"]["S_IVOL_120"].iloc[row, j])
    assert got_ivol == pytest.approx(manual_ivol, rel=1e-10, abs=1e-12)

    # Financial slow factors: level z-score on constant per-stock ROE (delta=0) and cash quality.
    roe = np.array([5.0 + c * 0.2 for c in range(panel.shape[1])])
    z_roe = (roe - roe[mask[row]].mean()) / roe[mask[row]].std(ddof=1)
    got_roe = slow["factors"]["S_ROE_QUAL"].iloc[row].to_numpy(dtype=float)
    ok_roe = np.isfinite(got_roe)
    assert ok_roe.sum() >= 5
    assert np.allclose(got_roe[ok_roe], 0.5 * z_roe[ok_roe], atol=1e-10)
    quality = np.array([(1.0 + c * 0.02 - (0.5 + c * 0.01)) / max(abs(8.0 + c * 0.1), 1.0)
                        for c in range(panel.shape[1])])
    z_q = (quality - quality[mask[row]].mean()) / quality[mask[row]].std(ddof=1)
    got_cfo = slow["factors"]["S_CFO_ACCEL"].iloc[row].to_numpy(dtype=float)
    ok_cfo = np.isfinite(got_cfo)
    assert ok_cfo.sum() >= 5
    assert np.allclose(got_cfo[ok_cfo], 0.5 * z_q[ok_cfo], atol=1e-10)

    # Hard filter excludes ST tail cells when ST is known.
    st_bar = len(panel.dates) - 1
    assert bool(slow["hardFilter"]["exclude"][st_bar, 1]) is True

    # G07: perturb everything after cutoff on both panels + leg returns, require bit-exact prefixes.
    ret_df = pd.DataFrame(
        np.random.default_rng(21).normal(0.0, 0.015, (len(panel.dates), 4)),
        index=panel.dates, columns=["#8", "S3", "S7", "A4"],
    )
    report = OPT.g07_option_b_check(panel, panel_300, ret_df, cutoff_index=200, seed=77)
    assert report["passed"] is True
    assert report["a4"]["exact"] and report["slowV2Exact"] and report["legsExact"]
    assert report["hardFilter"]["exact"]
    assert report["cutoffDate"] == str(panel.dates[200].date())
    # Perturbation actually changes post-cutoff inputs.
    perturbed = LIB._perturb_panel_after(panel, 200, seed=77)
    assert not np.allclose(perturbed.fields["close"][205:], panel.fields["close"][205:])


# ── 3. P1-P6 leg weight engine bounds + causal truncation ────────────────────────────────────

@pytest.mark.parametrize("scheme", ["P1", "P2", "P3", "P4", "P5", "P6"])
def test_leg_weight_schedule_constraints_and_causal_truncation(scheme):
    rng = np.random.default_rng(101)
    idx = pd.bdate_range("2022-01-03", periods=300, tz="UTC")
    if scheme in ("P1", "P2", "P3", "P4"):
        cols = ["#8", "S3", "S7"]
        scales = [0.012, 0.018, 0.025]
    else:
        cols = ["#8", "S3", "S7", "A4"]
        scales = [0.012, 0.018, 0.025, 0.032]
    leg_returns = pd.DataFrame(
        rng.normal(0.0, np.array(scales), (len(idx), len(cols))), index=idx, columns=cols,
    )
    result = OPT.compute_leg_weight_schedule(leg_returns, scheme, rebalance_every=20)
    weights = result["weights"]
    exposure = result["exposure"]
    assert list(weights.columns) == cols
    assert np.isfinite(weights.to_numpy()).all()
    assert np.isfinite(exposure.to_numpy()).all()
    assert np.allclose(weights.sum(axis=1), 1.0, atol=1e-10)
    assert (exposure >= 0.35 - 1e-10).all() and (exposure <= 0.95 + 1e-10).all()
    base_lo, base_hi = (0.15, 0.50) if scheme in ("P5", "P6") else (0.15, 0.55) if scheme != "P1" else (0.0, 1.0)
    if scheme == "P1":
        assert np.allclose(weights.to_numpy(), 1.0 / 3.0, atol=1e-10)
        assert np.allclose(exposure.to_numpy(), 0.95)
    for col in ("#8", "S3", "S7"):
        assert (weights[col] >= base_lo - 1e-9).all(), (scheme, col, weights[col].min())
        assert (weights[col] <= base_hi + 1e-9).all(), (scheme, col, weights[col].max())
    if "A4" in cols:
        assert (weights["A4"] >= 0.05 - 1e-9).all()
        assert (weights["A4"] <= 0.20 + 1e-9).all()
    if scheme in ("P4", "P6"):
        # With 1.2%-3.2% daily leg vols, the 12% target vol must actually bind somewhere.
        assert exposure.min() < 0.95 - 1e-6
    assert result["diagnostics"]
    assert result["diagnostics"][0]["barIndex"] == 0

    # Causal truncation perturbation: after cut, replace returns with huge noise; prefix must be bit-exact.
    cut = 140
    perturbed = leg_returns.copy()
    noise = rng.uniform(0.5, 3.0, (len(idx) - cut - 1, len(cols)))
    perturbed.iloc[cut + 1:, :] = perturbed.iloc[cut + 1:, :].to_numpy() * noise + 0.15
    again = OPT.compute_leg_weight_schedule(perturbed, scheme, rebalance_every=20)
    stop = cut + 1
    exact_w, mis_w = LIB._bit_equal(weights.to_numpy()[:stop], again["weights"].to_numpy()[:stop])
    exact_e, mis_e = LIB._bit_equal(exposure.to_numpy()[:stop], again["exposure"].to_numpy()[:stop])
    assert exact_w and mis_w == 0, (scheme, mis_w)
    assert exact_e and mis_e == 0, (scheme, mis_e)


def test_leg_weight_schedule_audited_fallback_when_history_short():
    idx = pd.bdate_range("2022-01-03", periods=5, tz="UTC")
    leg_returns = pd.DataFrame(
        np.random.default_rng(3).normal(0.0, 0.02, (5, 3)), index=idx, columns=["#8", "S3", "S7"],
    )
    result = OPT.compute_leg_weight_schedule(leg_returns, "P3", rebalance_every=20)
    diag = result["diagnostics"][0]
    assert diag["fallback"] is True
    assert diag["reason"] and "insufficient" in diag["reason"].lower() or "observations" in diag["reason"].lower()
    w = result["weights"].iloc[0].to_numpy()
    assert np.allclose(w.sum(), 1.0, atol=1e-10)
    assert (w >= 0.15 - 1e-9).all() and (w <= 0.55 + 1e-9).all()


# ── 4. MultiLegPortfolioStrategy on real ClockEngine ────────────────────────────────────────

def _build_md(n_bars: int, symbols: list[str], signals: dict[str, np.ndarray],
              prices: np.ndarray | None = None, start: str = "2024-01-02"):
    dates = pd.bdate_range(start, periods=n_bars, tz="UTC")
    open_ns = dates.as_unit("ns").asi8 + 9 * 3_600 * 10**9
    close_ns = dates.as_unit("ns").asi8 + 15 * 3_600 * 10**9
    n_syms = len(symbols)
    if prices is None:
        prices = (np.array([10.0, 20.0, 30.0, 15.0][:n_syms])[None, :]
                  + np.arange(n_bars)[:, None] * 0.01)
    px = np.asarray(prices, dtype=float)
    vol = np.full((n_bars, n_syms), 1_000_000.0)
    specs = [InstrumentSpec(
        symbol=sym, market="CN", asset_class="equity", currency="CNY",
        timezone="Asia/Shanghai", calendar_id="XSHG", min_qty=100, qty_step=100,
        commission_rate=0.0003, commission_min=5.0, slippage_bps=5.0, price_tick=0.01,
        sector="Tech",
        tax_schedule=(("2008-09-19", "2023-08-27", 0.0, 0.001), ("2023-08-28", None, 0.0, 0.0005)),
    ) for sym in symbols]
    signal_tables = {
        name: {"times_ns": close_ns.copy(), "values": {"value": np.asarray(arr, dtype=float)}}
        for name, arr in signals.items()
    }
    return build_market_data(
        specs=specs, open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=px, raw_high=px, raw_low=px, raw_close=px, raw_volume=vol,
        signals=signal_tables, session_calendar=[d.date().toordinal() for d in dates],
    )


def _engine_config() -> EngineConfig:
    return EngineConfig(
        initial_capital=1_000_000.0, currency="CNY", fill_mode="nextOpen",
        shorting="off", max_position=1.0, annualization=252, risk_free_per_day=0.0,
    )


def test_multileg_strategy_nets_overlap_on_real_clockengine():
    n_bars = 30
    symbols = ["A", "B", "C"]
    sig1 = np.tile(np.array([[3.0, 2.0, 1.0]]), (n_bars, 1))
    sig2 = np.tile(np.array([[5.0, 1.0, 4.0]]), (n_bars, 1))
    md = _build_md(n_bars, symbols, {"leg1": sig1, "leg2": sig2})
    wdf = pd.DataFrame({"leg1": 0.5, "leg2": 0.5}, index=range(n_bars))
    exp = pd.Series(0.95, index=range(n_bars))
    strat = OPT.MultiLegPortfolioStrategy(
        [
            {"name": "leg1", "signal": "leg1", "top_n": 2, "buffer": 0, "rebalance_every": 10},
            {"name": "leg2", "signal": "leg2", "top_n": 2, "buffer": 0, "rebalance_every": 10},
        ],
        {"weights": wdf, "exposure": exp}, rebalance_every=20,
    )
    res = ClockEngine(md, strat, _engine_config()).run()
    first = strat.snapshots[0]["submittedTargets"]
    # leg1 = A + B, leg2 = A + C at 0.5*0.95 each with 2 names per leg -> inner 0.2375 each.
    assert first["A"] == pytest.approx(0.475, abs=1e-12)
    assert first["B"] == pytest.approx(0.2375, abs=1e-12)
    assert first["C"] == pytest.approx(0.2375, abs=1e-12)
    assert sum(first.values()) == pytest.approx(0.95, abs=1e-12)
    # Overlap name A is submitted once (no duplicate buy) -> exactly 3 filled trades, one per symbol.
    buys = [o for o in res.orders if o.symbol == "A" and o.status == 3]
    assert len(buys) == 1
    assert len({o.symbol for o in res.orders if o.status == 3}) == 3
    assert len(res.trades) == 3


def test_multileg_strategy_3pct_drift_threshold_and_25bp_deadband_on_real_engine():
    n_bars = 45
    # 3% leg-weight drift threshold: legs never rebalance internally after bar 0.
    symbols = ["A", "B", "C", "D"]
    static_sig = np.tile(np.array([[4.0, 3.0, 2.0, 1.0]]), (n_bars, 1))
    md = _build_md(n_bars, symbols, {"leg1": static_sig, "leg2": static_sig})
    wdf = pd.DataFrame({"leg1": 0.5, "leg2": 0.5}, index=range(n_bars))
    wdf.loc[20:39, "leg1"] = 0.52
    wdf.loc[20:39, "leg2"] = 0.48
    wdf.loc[40:, "leg1"] = 0.60
    wdf.loc[40:, "leg2"] = 0.40
    exp = pd.Series(0.95, index=range(n_bars))
    strat = OPT.MultiLegPortfolioStrategy(
        [
            {"name": "leg1", "signal": "leg1", "top_n": 2, "buffer": 0, "rebalance_every": 1000},
            {"name": "leg2", "signal": "leg2", "top_n": 2, "buffer": 0, "rebalance_every": 1000},
        ],
        {"weights": wdf, "exposure": exp}, rebalance_every=20,
    )
    ClockEngine(md, strat, _engine_config()).run()
    by_bar = {snap["barIndex"]: snap for snap in strat.snapshots}
    assert by_bar[0]["weightTrigger"] is True and by_bar[0]["rebalanced"] is True
    assert by_bar[20]["weightTrigger"] is False and by_bar[20]["rebalanced"] is False
    assert by_bar[20]["drift"] == pytest.approx(0.02, abs=1e-12)
    assert by_bar[40]["weightTrigger"] is True and by_bar[40]["rebalanced"] is True
    assert by_bar[40]["drift"] == pytest.approx(0.10, abs=1e-12)

    # 25bp individual deadband: leg1 swaps B -> D at bar 10, keeping A's target unchanged (~0.2375).
    sig1 = np.tile(np.array([[3.0, 2.0, 0.5, 1.0]]), (n_bars, 1))
    sig2 = np.tile(np.array([[0.5, 3.0, 2.0, 0.0]]), (n_bars, 1))
    sig1[10:, :] = np.array([[3.0, 1.0, 0.5, 2.0]])  # selects A, D instead of A, B
    md2 = _build_md(n_bars, symbols, {"leg1": sig1, "leg2": sig2})
    w2 = pd.DataFrame({"leg1": 0.5, "leg2": 0.5}, index=range(n_bars))
    e2 = pd.Series(0.95, index=range(n_bars))
    strat2 = OPT.MultiLegPortfolioStrategy(
        [
            {"name": "leg1", "signal": "leg1", "top_n": 2, "buffer": 0, "rebalance_every": 10},
            {"name": "leg2", "signal": "leg2", "top_n": 2, "buffer": 0, "rebalance_every": 10},
        ],
        {"weights": w2, "exposure": e2}, rebalance_every=20,
    )
    res2 = ClockEngine(md2, strat2, _engine_config()).run()
    snaps = {snap["barIndex"]: snap for snap in strat2.snapshots}
    assert snaps[0]["submittedTargets"]["A"] == pytest.approx(0.2375, abs=1e-12)
    assert snaps[10]["legTrigger"] is True and snaps[10]["rebalanced"] is True
    # A's target is unchanged (within 25bp of actual) -> skipped; B reduced/new target; D bought.
    assert "A" in snaps[10]["skippedDeadband"]
    assert "A" not in snaps[10]["submittedTargets"]
    assert snaps[10]["submittedTargets"]["B"] == pytest.approx(0.2375, abs=1e-12)
    assert snaps[10]["submittedTargets"]["D"] == pytest.approx(0.2375, abs=1e-12)
    # A was bought only once across the whole run (no needless re-trade from deadband).
    a_trades = [t for t in res2.trades if t.symbol == "A"]
    assert len(a_trades) == 1
    assert len([o for o in res2.orders if o.symbol == "A" and o.status == 3]) == 1


# ── 5. LowTurnoverSignalStrategy + diagnostics ──────────────────────────────────────────────

class _FakeSignals:
    def __init__(self, scores):
        self.scores = scores

    def cross_section(self, name, field=None):
        return dict(self.scores)


class _FakePortfolio:
    def __init__(self, held):
        self.held = {k: SimpleNamespace(qty=v) for k, v in held.items()}

    def positions(self):
        return dict(self.held)

    def position_qty(self, sym):
        return float(getattr(self.held.get(sym), "qty", 0.0))


class _FakeBroker:
    def __init__(self):
        self.calls = []

    def rebalance_weights(self, targets, **kwargs):
        self.calls.append((dict(targets), dict(kwargs)))


class _FakeCtx:
    def __init__(self, scores, held=None, bar_index=0):
        self.bar_index = bar_index
        self.signals = _FakeSignals(scores)
        self.portfolio = _FakePortfolio(held or {})
        self.broker = _FakeBroker()
        self._engine = SimpleNamespace(_warmup_mode=False)


def test_low_turnover_strategy_buffer60_and_sticky_bonus():
    # Fixed slots with buffer=60: held rank 40 retained inside Top(3+60), rank 64 falls out.
    scores = {f"S{i:03d}": float(100 - i) for i in range(70)}
    strat = OPT.LowTurnoverSignalStrategy(top_n=3, buffer=60, rebalance_every=20, invest=0.95)
    strat.on_start(None)
    ctx = _FakeCtx(scores, held={"S040": 1.0, "S064": 1.0}, bar_index=0)
    strat.on_bars(ctx, {})
    targets, kwargs = ctx.broker.calls[-1]
    assert set(targets) == {"S040", "S000", "S001"}
    assert "S064" not in targets
    assert len(targets) == 3
    assert all(abs(w - 0.95 / 3) < 1e-12 for w in targets.values())
    assert kwargs.get("close_missing") is True

    # Sticky +0.35 * cross-sectional std lifts held D above C when buffer=0.
    sticky_scores = {"A": 10.0, "B": 9.0, "C": 8.9, "D": 8.8}
    plain = OPT.LowTurnoverSignalStrategy(top_n=3, buffer=0, rebalance_every=20, sticky_sigma=0.0)
    plain.on_start(None)
    ctx_plain = _FakeCtx(sticky_scores, held={"D": 1.0}, bar_index=0)
    plain.on_bars(ctx_plain, {})
    plain_targets, _ = ctx_plain.broker.calls[-1]
    assert set(plain_targets) == {"A", "B", "C"}

    sticky = OPT.LowTurnoverSignalStrategy(top_n=3, buffer=0, rebalance_every=20, sticky_sigma=0.35)
    sticky.on_start(None)
    ctx_sticky = _FakeCtx(sticky_scores, held={"D": 1.0}, bar_index=0)
    sticky.on_bars(ctx_sticky, {})
    sticky_targets, _ = ctx_sticky.broker.calls[-1]
    std = float(np.std(np.array(list(sticky_scores.values())), ddof=1))
    assert sticky.last_adjusted_scores["D"] == pytest.approx(8.8 + 0.35 * std, abs=1e-12)
    assert set(sticky_targets) == {"A", "B", "D"}

    # Rebalance cadence: no extra call within rebalance_every bars.
    calls_before = len(ctx_sticky.broker.calls)
    ctx_sticky.bar_index = 5
    ctx_sticky.signals.scores = {"A": 10.0, "B": 9.0, "C": 8.9, "D": 8.8}
    sticky.on_bars(ctx_sticky, {})
    assert len(ctx_sticky.broker.calls) == calls_before
    ctx_sticky.bar_index = 20
    sticky.on_bars(ctx_sticky, {})
    assert len(ctx_sticky.broker.calls) == calls_before + 1


def test_top_n_uniqueness_diagnostics_and_tie_detection():
    rng = np.random.default_rng(44)
    t_len, n_cols = 30, 25
    signal = rng.normal(size=(t_len, n_cols))
    member = np.ones((t_len, n_cols), dtype=bool)
    diag = OPT.top_n_uniqueness_diagnostics(signal, member, [0, 10, 20], top_n=20)
    assert diag["rebalance"]
    assert diag["medianUnique"] == pytest.approx(20.0)
    assert diag["minUnique"] == 20 and diag["maxUnique"] == 20
    assert diag["meanTieRate"] == pytest.approx(0.0)
    assert diag["latest"]["uniqueScores"] == 20

    tied = np.tile(np.arange(n_cols, dtype=float) // 5, (t_len, 1))
    diag_tied = OPT.top_n_uniqueness_diagnostics(tied, member, [0, 10, 20], top_n=20)
    # top-20 values come from four 5-way tied blocks -> only 4 unique scores.
    assert diag_tied["latest"]["uniqueScores"] == 4
    assert diag_tied["medianUnique"] == pytest.approx(4.0)
    assert diag_tied["latest"]["tieRate"] == pytest.approx(0.8)
    assert diag_tied["passesMedianAtLeastTopN"] is False

    # DataFrame input with dates & member masking.
    idx = pd.bdate_range("2024-01-02", periods=t_len, tz="UTC")
    df = pd.DataFrame(signal, index=idx, columns=[f"S{i}" for i in range(n_cols)])
    diag_df = OPT.top_n_uniqueness_diagnostics(df, member, [5], top_n=20)
    assert diag_df["rebalance"][0]["date"] == str(idx[5])


# ── 6. Review fixes: dynamic P2-P6 schedules & solver provenance ─────────────────────────────

def test_p2_to_p6_dynamic_weights_solver_provenance_and_causal_truncation():
    rng = np.random.default_rng(2027)
    idx = pd.bdate_range("2022-01-03", periods=300, tz="UTC")
    expected_methods = {
        "P2": "invvol60",
        "P3": "allocation_solver.fit_period(risk_parity,ledoit_wolf)",
        "P4": "invvol60+vt12",
        "P5": "skfolio.RiskBudgeting(LedoitWolf)",
        "P6": "invvol60+vt12",
    }
    for scheme, method in expected_methods.items():
        if scheme in ("P2", "P3", "P4"):
            cols = ["#8", "S3", "S7"]
            scales = np.array([0.01, 0.02, 0.04])
        else:
            cols = ["#8", "S3", "S7", "A4"]
            scales = np.array([0.01, 0.02, 0.03, 0.05])
        leg_returns = pd.DataFrame(rng.normal(0.0, scales, (len(idx), len(cols))), index=idx, columns=cols)
        result = OPT.compute_leg_weight_schedule(leg_returns, scheme, rebalance_every=20)
        weights = result["weights"]
        assert len(weights.drop_duplicates()) > 1, f"{scheme} weights must be dynamic after warm-up"
        # After warm-up (>= lookback 120) every solve succeeds with the expected audited method.
        warm_diag = [d for d in result["diagnostics"] if d["barIndex"] >= 120]
        assert warm_diag, scheme
        for diag in warm_diag:
            assert diag["fallback"] is False, (scheme, diag)
            assert diag["method"] == method, (scheme, diag["method"])
        last_w = weights.iloc[-1]
        assert last_w["#8"] > last_w["S7"] + 0.05, (scheme, last_w.to_dict())
        if scheme in ("P5", "P6"):
            assert last_w["A4"] < last_w["S7"], (scheme, last_w.to_dict())
            assert 0.05 - 1e-9 <= last_w["A4"] <= 0.20 + 1e-9
        # Causal truncation under dynamic weights: perturbing t > cut leaves prefix bit-exact.
        cut = 150
        perturbed = leg_returns.copy()
        noise = rng.uniform(0.2, 3.0, (len(idx) - cut - 1, len(cols)))
        perturbed.iloc[cut + 1:, :] = perturbed.iloc[cut + 1:, :].to_numpy() * noise + 0.2
        again = OPT.compute_leg_weight_schedule(perturbed, scheme, rebalance_every=20)
        stop = cut + 1
        exact_w, mis_w = LIB._bit_equal(weights.to_numpy()[:stop], again["weights"].to_numpy()[:stop])
        exact_e, mis_e = LIB._bit_equal(result["exposure"].to_numpy()[:stop], again["exposure"].to_numpy()[:stop])
        assert exact_w and mis_w == 0, (scheme, mis_w)
        assert exact_e and mis_e == 0, (scheme, mis_e)

    # P2 manual causal 60d inverse-vol projection at t=120 must match within 1e-10.
    rng2 = np.random.default_rng(91)
    r2 = pd.DataFrame(rng2.normal(0.0, [0.01, 0.02, 0.04], (300, 3)), index=idx, columns=["#8", "S3", "S7"])
    p2 = OPT.compute_leg_weight_schedule(r2, "P2", rebalance_every=20)
    window = r2.iloc[61:121]
    vol = window.std(ddof=1).to_numpy()
    raw = (1.0 / vol) / (1.0 / vol).sum()
    lo = np.array([0.15, 0.15, 0.15])
    hi = np.array([0.55, 0.55, 0.55])
    manual = raw.copy()
    for _ in range(100):
        manual = np.clip(manual, lo, hi)
        diff = 1.0 - manual.sum()
        if abs(diff) < 1e-14:
            break
        room = (hi - manual) if diff > 0 else (manual - lo)
        add = diff * room / room.sum()
        manual = manual + add
    manual = np.clip(manual, lo, hi)
    manual = manual / manual.sum()
    assert np.allclose(p2["weights"].iloc[120].to_numpy(), manual, atol=1e-10, rtol=0)


def test_a4_signalpanel_and_signalcodedata_consistency_and_industry_na():
    panel = _make_panel(n_days=320, n_cols=10, seed=13)
    from_panel = OPT.compute_a4_frog_pan_score(panel)
    from_code = OPT.compute_a4_frog_pan_score(SignalCodeData(panel))
    a_panel = from_panel.to_numpy()
    a_code = from_code.to_numpy()
    assert np.array_equal(np.isnan(a_panel), np.isnan(a_code))
    assert np.allclose(a_panel, a_code, atol=1e-12, rtol=0, equal_nan=True)

    # pd.NA / None / literal 'nan' industry labels must not collapse into one peer group.
    panel2 = _make_panel(n_days=320, n_cols=10, seed=14)
    labels = panel2.industry.to_numpy(dtype=object).copy()
    labels[:, 8] = pd.NA
    labels[:, 9] = None
    panel2.industry = pd.DataFrame(labels, index=panel2.dates, columns=panel2.columns)
    slow = OPT.compute_slow_v2_factors(panel2)["factors"]["S_IND_MOM_SLOW"]
    # Names with missing industry must stay NaN rather than forming a shared "nan"/"<NA>" group.
    assert slow.iloc[-30:, 8].isna().all()
    assert slow.iloc[-30:, 9].isna().all()


# ── 7. Review fixes: MultiLeg actual drift / set equality / empty submission ─────────────────

def test_multileg_p1_style_price_drift_triggers_monthly_rebalance_and_set_order_ignored():
    n_bars = 45
    symbols = ["A", "B"]
    sig1 = np.tile(np.array([[3.0, 1.0]]), (n_bars, 1))  # leg1 selects A only
    sig2 = np.tile(np.array([[1.0, 3.0]]), (n_bars, 1))  # leg2 selects B only
    prices = np.array([[10.0 * (1.16 ** (t / 20.0)), 10.0] for t in range(n_bars)])
    md = _build_md(n_bars, symbols, {"leg1": sig1, "leg2": sig2}, prices=prices)
    wdf = pd.DataFrame({"leg1": 0.5, "leg2": 0.5}, index=range(n_bars))
    exp = pd.Series(0.95, index=range(n_bars))
    strat = OPT.MultiLegPortfolioStrategy(
        [
            {"name": "leg1", "signal": "leg1", "top_n": 1, "buffer": 0, "rebalance_every": 1000},
            {"name": "leg2", "signal": "leg2", "top_n": 1, "buffer": 0, "rebalance_every": 1000},
        ],
        {"weights": wdf, "exposure": exp}, rebalance_every=20,
    )
    ClockEngine(md, strat, _engine_config()).run()
    by_bar = {snap["barIndex"]: snap for snap in strat.snapshots}
    snap20 = by_bar[20]
    assert snap20["weightEvalDue"] is True
    assert snap20["actualLegWeights"]["leg1"] > 0.53
    assert snap20["drift"] > 0.03
    assert snap20["weightTrigger"] is True
    assert snap20["submittedTargets"]

    # Same held set, only intra-leg score order swaps at bar 10 -> must not set legTrigger.
    n_bars2 = 25
    syms2 = ["A", "B", "C"]
    scores_leg = np.tile(np.array([[3.0, 2.0, 1.0]]), (n_bars2, 1))
    scores_leg[10:, :] = np.array([[2.0, 3.0, 1.0]])  # same top2 set {A,B}, swapped order
    md2 = _build_md(n_bars2, syms2, {"leg1": scores_leg})
    w2 = pd.DataFrame({"leg1": 1.0}, index=range(n_bars2))
    e2 = pd.Series(0.95, index=range(n_bars2))
    strat2 = OPT.MultiLegPortfolioStrategy(
        [{"name": "leg1", "signal": "leg1", "top_n": 2, "buffer": 0, "rebalance_every": 10}],
        {"weights": w2, "exposure": e2}, rebalance_every=50,
    )
    ClockEngine(md2, strat2, _engine_config()).run()
    snaps2 = {snap["barIndex"]: snap for snap in strat2.snapshots}
    assert snaps2[0]["legTrigger"] is True  # initial empty -> {A,B}
    assert snaps2[10]["legTrigger"] is False
    assert snaps2[10]["submittedTargets"] == {}


def test_multileg_all_deadband_skips_broker_call_on_real_engine():
    n_bars = 45
    symbols = ["A", "B"]
    # Both legs hold the same two names; changing leg weights does not change aggregate stock targets.
    sig = np.tile(np.array([[3.0, 2.0]]), (n_bars, 1))
    prices = np.tile(np.array([[10.0, 10.0]]), (n_bars, 1))
    md = _build_md(n_bars, symbols, {"leg1": sig, "leg2": sig}, prices=prices)
    wdf = pd.DataFrame({"leg1": 0.5, "leg2": 0.5}, index=range(n_bars))
    wdf.loc[20:, "leg1"] = 0.54
    wdf.loc[20:, "leg2"] = 0.46
    exp = pd.Series(0.95, index=range(n_bars))
    strat = OPT.MultiLegPortfolioStrategy(
        [
            {"name": "leg1", "signal": "leg1", "top_n": 2, "buffer": 0, "rebalance_every": 1000},
            {"name": "leg2", "signal": "leg2", "top_n": 2, "buffer": 0, "rebalance_every": 1000},
        ],
        {"weights": wdf, "exposure": exp}, rebalance_every=20,
    )
    res = ClockEngine(md, strat, _engine_config()).run()
    snaps = {snap["barIndex"]: snap for snap in strat.snapshots}
    assert snaps[20]["weightTrigger"] is True  # leg-weight schedule drift 0.04 > 0.03
    assert snaps[20]["triggered"] is True
    assert snaps[20]["submittedTargets"] == {}
    assert snaps[20]["rebalanced"] is False
    assert strat.submitted_orders_calls == 1  # only the initial investment call
    assert len(res.trades) == 2  # no churn orders at bar 20


def test_schedule_arrays_reject_mismatched_datetime_index_and_bad_industry_groups():
    panel_sched = pd.DataFrame(
        {"leg1": [0.5, 0.5], "leg2": [0.5, 0.5]},
        index=pd.bdate_range("2024-01-02", periods=2, tz="UTC"),
    )
    with pytest.raises(ValueError, match="does not match panel bars"):
        OPT._schedule_arrays(panel_sched, ["leg1", "leg2"], n_bars=10, default_exposure=0.95)
    # Integer bar-indexed partial schedule is explicitly aligned by bar index with ffill.
    int_sched = pd.DataFrame({"leg1": [0.4, 0.6], "leg2": [0.6, 0.4]}, index=[0, 5])
    w, e = OPT._schedule_arrays(int_sched, ["leg1", "leg2"], n_bars=7, default_exposure=0.95)
    assert w.shape == (7, 2) and np.allclose(w.sum(axis=1), 1.0)
    assert np.allclose(w[:5, 0], 0.4) and np.allclose(w[5:, 0], 0.6)
    assert np.allclose(e, 0.95)
