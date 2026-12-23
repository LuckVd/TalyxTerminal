"""Reusable causal infrastructure for the QAC-1226 / QAC-1229 Option B study.

Two independent tracks are supported, with no out-of-sample results embedded here:

* Track 1 (portfolio allocation): causal ``A4`` path-smoothed momentum signal,
  causal monthly leg-weight schedules ``P1``-``P6`` and the stock-level
  ``MultiLegPortfolioStrategy`` for the Quant ``ClockEngine``.
* Track 2 (low-turnover multifactor): the eight ``SLOW_V2`` slow factors built
  on the point-in-time financial snapshot in ``quant_multifactor_lib``, a
  buffered / sticky ``LowTurnoverSignalStrategy`` and Top-N uniqueness
  diagnostics.
* Anti-lookahead: ``g07_option_b_check`` perturbs market data, corporate
  actions, financials and ST rows after a cutoff and verifies bit-exact
  equality up to the cutoff for every component.

Everything is read-only and deterministic; no function reads or writes the
network, market store, Quant store, or existing recommendation modules.
"""
from __future__ import annotations

import math
import warnings
from typing import Any

import numpy as np
import pandas as pd

from scripts import quant_multifactor_lib as LIB

TRADING_DAYS = 252
DAY_MS = 86_400_000
MAD_SCALE = 1.4826

SLOW_V2_NAMES: tuple[str, ...] = (
    "S_IVOL_120",
    "S_HIGH52_SMOOTH",
    "S_MOM_12_1",
    "S_TURN_TREND",
    "S_SKEW_120",
    "S_IND_MOM_SLOW",
    "S_ROE_QUAL",
    "S_CFO_ACCEL",
)

SCHEMES: dict[str, dict[str, Any]] = {
    "P1": {"kind": "equal", "legs": 3, "base": (0.10, 0.90), "sat": None,
           "exposure": 0.95, "target_vol": None},
    "P2": {"kind": "invvol", "lookback": 60, "legs": 3, "base": (0.15, 0.55), "sat": None,
           "exposure": 0.95, "target_vol": None},
    "P3": {"kind": "risk_parity", "lookback": 120, "legs": 3, "base": (0.15, 0.55), "sat": None,
           "exposure": 0.95, "target_vol": None},
    "P4": {"kind": "invvol", "lookback": 60, "legs": 3, "base": (0.15, 0.55), "sat": None,
           "exposure": 0.95, "target_vol": 0.12},
    "P5": {"kind": "risk_parity", "lookback": 120, "legs": 4, "base": (0.15, 0.50),
           "sat": (0.05, 0.20), "exposure": 0.95, "target_vol": None},
    "P6": {"kind": "invvol", "lookback": 60, "legs": 4, "base": (0.15, 0.50),
           "sat": (0.05, 0.20), "exposure": 0.95, "target_vol": 0.12},
}
EXPOSURE_BOUNDS = (0.35, 0.95)
TRACK2_ETFS = {"#8", "S3", "S7", "A4", "BASE8"}


# ── small numerical helpers ───────────────────────────────────────────────────────────────────

def _safe_frame(values: Any, index: pd.Index, columns: list[str]) -> pd.DataFrame:
    if isinstance(values, pd.DataFrame):
        out = values.reindex(index=index, columns=columns).astype(np.float64)
    else:
        arr = np.asarray(values, dtype=np.float64)
        if arr.ndim == 1:
            arr = np.broadcast_to(arr[:, None] if len(arr) == len(index) else arr, (len(index), len(columns)))
        out = pd.DataFrame(arr, index=index, columns=columns, dtype=np.float64)
    return out.replace([np.inf, -np.inf], np.nan)


def _member_array(member: Any, index: pd.Index, columns: list[str]) -> np.ndarray:
    if member is None:
        return np.ones((len(index), len(columns)), dtype=bool)
    return np.asarray(LIB._as_member(member, index, columns), dtype=bool)


def _mad3_zscore(frame: pd.DataFrame, mask: np.ndarray) -> pd.DataFrame:
    arr = np.asarray(frame, dtype=np.float64)
    arr = np.where(mask & np.isfinite(arr), arr, np.nan)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        med = np.nanmedian(arr, axis=1, keepdims=True)
        mad = np.nanmedian(np.abs(arr - med), axis=1, keepdims=True)
    limit = 3.0 * MAD_SCALE * mad
    has_spread = np.isfinite(limit) & (limit > 0.0)
    clipped = np.where(np.isfinite(arr), np.clip(arr, np.where(has_spread, med - limit, -np.inf),
                                                 np.where(has_spread, med + limit, np.inf)), np.nan)
    return LIB.cs_z(pd.DataFrame(clipped, index=frame.index, columns=frame.columns), mask)


def _project_bounded(weights: np.ndarray, lower: np.ndarray, upper: np.ndarray) -> np.ndarray:
    """Project weights onto {sum=1, lower<=w<=upper} via bounded water-filling."""
    w = np.asarray(weights, dtype=np.float64).copy()
    lo = np.asarray(lower, dtype=np.float64)
    hi = np.asarray(upper, dtype=np.float64)
    if w.shape != lo.shape or w.shape != hi.shape:
        raise ValueError("weight/bound shape mismatch")
    if float(lo.sum()) > 1.0 + 1e-12 or float(hi.sum()) < 1.0 - 1e-12:
        raise ValueError("infeasible weight bounds")
    w = np.where(np.isfinite(w), w, lo)
    w = np.maximum(w, 1e-12)
    for _ in range(200):
        w = np.clip(w, lo, hi)
        diff = 1.0 - float(w.sum())
        if abs(diff) <= 1e-13:
            break
        if diff > 0.0:
            room = hi - w
            active = room > 1e-15
            if not active.any():
                break
            w[active] += diff * room[active] / float(room[active].sum())
        else:
            room = w - lo
            active = room > 1e-15
            if not active.any():
                break
            w[active] -= (-diff) * room[active] / float(room[active].sum())
    w = np.clip(w, lo, hi)
    total = float(w.sum())
    if total <= 0.0:
        raise ValueError("zero projected weight sum")
    return w / total


def _equal_weights(n: int, lower: np.ndarray, upper: np.ndarray) -> np.ndarray:
    return _project_bounded(np.full(int(n), 1.0 / max(int(n), 1)), lower, upper)


def _invvol_weights(window: pd.DataFrame, lower: np.ndarray, upper: np.ndarray) -> np.ndarray:
    clean = window.dropna(axis=0, how="any")
    if len(clean) < 2:
        raise ValueError("insufficient observations for inverse volatility")
    vol = clean.std(ddof=1).to_numpy(dtype=np.float64)
    if not np.isfinite(vol).all() or (vol <= 0.0).any():
        raise ValueError("non-positive volatility column")
    raw = 1.0 / vol
    raw = raw / float(raw.sum())
    return _project_bounded(raw, lower, upper)


def _risk_parity_weights(window: pd.DataFrame, lower: np.ndarray, upper: np.ndarray,
                         columns: list[str], cov_annual: float = TRADING_DAYS) -> tuple[np.ndarray, dict[str, Any]]:
    """Quant-native risk parity: allocation_solver for uniform bounds, else skfolio RiskBudgeting arrays."""
    clean = window.dropna(axis=0, how="any")
    if len(clean) < 20:
        raise ValueError("insufficient observations for Ledoit-Wolf risk parity")
    uniform = bool(np.allclose(lower, lower[0]) and np.allclose(upper, upper[0]))
    attempts: list[dict[str, Any]] = []
    if uniform:
        try:
            from modules.quant.native import allocation_solver as ALLOC

            settings = {
                "objective": "risk_parity",
                "covariance": "ledoit_wolf",
                "pool": [{"ticker": str(c)} for c in columns],
                "frequency": "daily",
                "risk_free": "zero",
                "min_weight": float(lower[0]) * 100.0,
                "max_weight": float(upper[0]) * 100.0,
                "costs": [],
            }
            result = ALLOC.fit_period(clean, settings, cov_annual=float(cov_annual))
            w = np.asarray([float(result["weights"].get(c, np.nan)) for c in columns], dtype=np.float64)
            if (str(result.get("status")) in ("optimal", "optimal_inaccurate") and np.isfinite(w).all()
                    and abs(float(w.sum()) - 1.0) <= 1e-6 and bool(np.all(w >= lower - 1e-8))
                    and bool(np.all(w <= upper + 1e-8))):
                return w, {"method": "allocation_solver.fit_period(risk_parity,ledoit_wolf)",
                           "status": str(result.get("status")), "attempts": attempts}
            attempts.append({"method": "allocation_solver.fit_period", "error": f"invalid weights/status {result.get('status')}"})
        except Exception as exc:  # noqa: BLE001 - audited fallback to direct skfolio RiskBudgeting
            attempts.append({"method": "allocation_solver.fit_period", "error": f"{type(exc).__name__}: {exc}"})
    try:
        from skfolio.moments import EmpiricalMu, LedoitWolf
        from skfolio.optimization import RiskBudgeting
        from skfolio.prior import EmpiricalPrior

        prior = EmpiricalPrior(covariance_estimator=LedoitWolf(), mu_estimator=EmpiricalMu())
        model = RiskBudgeting(
            prior_estimator=prior,
            min_weights=lower.astype(np.float64),
            max_weights=upper.astype(np.float64),
        )
        model.fit(clean)
        w = np.asarray(model.weights_, dtype=np.float64)
        if not (np.isfinite(w).all() and abs(float(w.sum()) - 1.0) <= 1e-6
                and bool(np.all(w >= lower - 1e-7)) and bool(np.all(w <= upper + 1e-7))):
            raise ValueError("skfolio RiskBudgeting returned infeasible weights")
        return w, {"method": "skfolio.RiskBudgeting(LedoitWolf)", "status": "optimal", "attempts": attempts}
    except Exception as exc:  # noqa: BLE001
        attempts.append({"method": "skfolio.RiskBudgeting", "error": f"{type(exc).__name__}: {exc}"})
        raise ValueError("; ".join(f"{a['method']}: {a['error']}" for a in attempts)) from exc


# ── Track 1: A4 causal signal ──────────────────────────────────────────────────────────────────

def compute_a4_frog_pan_score(panel: Any, member: Any = None) -> pd.DataFrame:
    """Causal ``A4`` path-smoothed momentum signal (``csi300-frog-pan-250-v1``).

    ``Ret(t-20, t-250) * PosDaysRatio(t-250..t-20)`` -> MAD3 -> zscore ->
    industry + log-size N1 neutralization.  Only member cells are populated.
    """
    v = LIB._view(panel)
    mask = v.member if member is None else _member_array(member, v.dates, v.columns)
    close = v.close.where(v.close > 0.0)
    ret = (close / close.shift(1) - 1.0).replace([np.inf, -np.inf], np.nan)
    mom = (close.shift(20) / close.shift(250) - 1.0).replace([np.inf, -np.inf], np.nan)
    up = ret.where(np.isfinite(ret)).gt(0.0).astype(np.float64)
    up = up.where(np.isfinite(ret))
    pos_ratio = up.rolling(230, min_periods=115).mean().shift(20)
    raw = (mom * pos_ratio).replace([np.inf, -np.inf], np.nan)
    z = _mad3_zscore(raw, mask)
    if v.shares is not None:
        fields = getattr(panel, "fields", None)
        if isinstance(fields, dict) and fields.get("raw_close") is not None:
            raw_close = np.asarray(fields["raw_close"], dtype=np.float64)
        else:
            fallback = v.close.to_numpy(dtype=np.float64)
            candidate = getattr(panel, "raw_close", fallback)
            try:
                raw_close = np.asarray(candidate, dtype=np.float64)
            except (TypeError, ValueError):
                raw_close = fallback
            if raw_close.shape != v.close.shape:
                raw_close = fallback
        with np.errstate(invalid="ignore"):
            size = np.where((raw_close > 0.0) & (v.shares > 0.0), raw_close * v.shares, np.nan)
    else:
        if hasattr(panel, "derived"):
            size = np.asarray(panel.derived("size"), dtype=np.float64)
        else:
            size = np.full(len(v.dates) * len(v.columns), np.nan).reshape(len(v.dates), len(v.columns))
    out = LIB.neutralize_n1(z, industry=v.industry, size=size, member=mask)
    arr = np.asarray(out, dtype=np.float64)
    arr = np.where(mask & np.isfinite(arr), arr, np.nan)
    return pd.DataFrame(arr, index=v.dates, columns=v.columns)


# ── Track 2: SLOW_V2 factors ───────────────────────────────────────────────────────────────────

def _f_s_ivol_120(v: LIB._View) -> pd.DataFrame:
    ret = (v.close / v.close.shift(1) - 1.0).replace([np.inf, -np.inf], np.nan)
    ret_arr = ret.to_numpy(dtype=np.float64)
    member = v.member
    valid_pool = member & np.isfinite(ret_arr)
    counts = valid_pool.sum(axis=1).astype(np.float64)
    sums = np.where(valid_pool, ret_arr, 0.0).sum(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        pool = np.where(counts > 0.0, sums / np.maximum(counts, 1.0), np.nan)
    x = np.broadcast_to(pool[:, None], ret.shape)
    valid = np.isfinite(x) & np.isfinite(ret_arr)
    X = pd.DataFrame(np.where(valid, x, np.nan), index=v.dates, columns=v.columns)
    Y = pd.DataFrame(np.where(valid, ret_arr, np.nan), index=v.dates, columns=v.columns)
    window, min_obs = 120, 80

    def roll(frame: pd.DataFrame):
        return frame.rolling(window, min_periods=min_obs)

    n = roll(X).count().to_numpy(dtype=np.float64)
    sx = roll(X).sum().to_numpy(dtype=np.float64)
    sy = roll(Y).sum().to_numpy(dtype=np.float64)
    sxy = roll(X * Y).sum().to_numpy(dtype=np.float64)
    sx2 = roll(X * X).sum().to_numpy(dtype=np.float64)
    sy2 = roll(Y * Y).sum().to_numpy(dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        denom = n * sx2 - sx * sx
        slope = np.where(denom > 0.0, (n * sxy - sx * sy) / denom, 0.0)
        intercept = np.where(n > 0.0, (sy - slope * sx) / n, np.nan)
        sse = (sy2 - 2.0 * intercept * sy - 2.0 * slope * sxy + n * intercept * intercept
               + 2.0 * intercept * slope * sx + slope * slope * sx2)
        sse = np.where(np.isfinite(sse), np.maximum(sse, 0.0), np.nan)
        residual_var = np.where(n > 2.0, sse / (n - 2.0), np.nan)
        std = np.sqrt(residual_var)
    arr = np.where(member & np.isfinite(std), -std, np.nan)
    return pd.DataFrame(arr, index=v.dates, columns=v.columns)


def _f_s_high52_smooth(v: LIB._View) -> pd.DataFrame:
    roll_max = v.high.rolling(250, min_periods=125).max()
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = v.close / roll_max.where(roll_max > 0.0)
    ratio = ratio.replace([np.inf, -np.inf], np.nan)
    smooth = ratio.ewm(span=20, adjust=False, min_periods=1).mean()
    arr = np.where(v.member & np.isfinite(smooth), smooth, np.nan)
    return pd.DataFrame(arr, index=v.dates, columns=v.columns)


def _f_s_mom_12_1(v: LIB._View) -> pd.DataFrame:
    close = v.close.where(v.close > 0.0)
    ret = (close / close.shift(1) - 1.0).replace([np.inf, -np.inf], np.nan)
    mom = (close.shift(20) / close.shift(250) - 1.0).replace([np.inf, -np.inf], np.nan)
    vol = ret.rolling(230, min_periods=115).std(ddof=1).shift(20)
    with np.errstate(divide="ignore", invalid="ignore"):
        value = np.where((vol > 0.0) & np.isfinite(vol) & np.isfinite(mom), mom / vol, np.nan)
    value = np.where(v.member, value, np.nan)
    return pd.DataFrame(value, index=v.dates, columns=v.columns)


def _f_s_turn_trend(v: LIB._View) -> pd.DataFrame:
    short = v.amount.rolling(60, min_periods=60).mean()
    long = v.amount.rolling(240, min_periods=120).mean()
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where((short > 0.0) & (long > 0.0), short / long, np.nan)
        value = -np.log(ratio)
    value = np.where(v.member, value, np.nan)
    return pd.DataFrame(value, index=v.dates, columns=v.columns)


def _f_s_skew_120(v: LIB._View) -> pd.DataFrame:
    ret = (v.close / v.close.shift(1) - 1.0).replace([np.inf, -np.inf], np.nan)
    skew = ret.rolling(120, min_periods=80).skew()
    value = np.where(v.member & np.isfinite(skew), -skew, np.nan)
    return pd.DataFrame(value, index=v.dates, columns=v.columns)


def _mixed_industry_momentum(v: LIB._View, short: int, long: int) -> pd.DataFrame:
    r_short = (v.close / v.close.shift(short) - 1.0).replace([np.inf, -np.inf], np.nan)
    r_long = (v.close / v.close.shift(long) - 1.0).replace([np.inf, -np.inf], np.nan)
    mixed = (0.5 * r_short + 0.5 * r_long).to_numpy(dtype=np.float64)
    mixed = np.where(np.isfinite(mixed), mixed, np.nan)
    out = np.full(mixed.shape, np.nan, dtype=np.float64)
    if v.industry is None:
        return pd.DataFrame(out, index=v.dates, columns=v.columns)
    labels = v.industry.reindex(index=v.dates, columns=v.columns).to_numpy(dtype=object)
    member = v.member
    for t in range(len(v.dates)):
        row = mixed[t]
        lab = labels[t]
        valid = member[t] & np.isfinite(row)
        keys = []
        for j in range(len(v.columns)):
            if not valid[j]:
                keys.append(None)
                continue
            item = lab[j]
            try:
                missing = bool(pd.isna(item))
            except (TypeError, ValueError):
                missing = False
            if item is None or missing:
                keys.append(None)
                continue
            text_label = str(item).strip()
            if not text_label or text_label.lower() in ("nan", "none", "<na>"):
                keys.append(None)
                continue
            keys.append(text_label)
        usable = np.array([k is not None for k in keys], dtype=bool)
        if usable.sum() < 2:
            continue
        mkt = float(np.nanmean(row[usable]))
        key_arr = np.array([k for k in keys if k is not None], dtype=object)
        vals = row[usable]
        codes, uniques = pd.factorize(key_arr)
        counts = np.bincount(codes, minlength=len(uniques)).astype(np.float64)
        sums = np.bincount(codes, weights=vals, minlength=len(uniques))
        idx_usable = np.flatnonzero(usable)
        for pos, j in enumerate(idx_usable):
            c = codes[pos]
            if counts[c] > 1.0:
                ex_self = (sums[c] - row[j]) / (counts[c] - 1.0)
                out[t, j] = ex_self - mkt
    return pd.DataFrame(out, index=v.dates, columns=v.columns)


def _f_s_roe_qual(data: Any, v: LIB._View, fin: LIB._FinSnapshot | None) -> pd.DataFrame:
    if fin is None:
        fin = LIB._financial_snapshot(v)
    a = fin.arrays
    fresh = a["fresh"]["roe"]
    roe = a["roe"]
    roe_yago = a["roe_yago"]
    base = np.where(fresh & np.isfinite(roe), roe, np.nan)
    z_level = LIB.cs_z(LIB._frame(base, v), v.member)
    delta = np.where(fresh & np.isfinite(roe) & np.isfinite(roe_yago), roe - roe_yago, np.nan)
    z_delta = LIB.cs_z(LIB._frame(delta, v), v.member)
    out = 0.5 * z_level + 0.5 * z_delta
    return out.where(np.isfinite(z_level) & np.isfinite(z_delta))


def compute_slow_v2_factors(data: Any, *, include_hard_filter: bool = True,
                            staleness_days: float = LIB.FIN_STALENESS_DAYS) -> dict[str, Any]:
    """Return ``{"factors": {8 slow factors}, "hardFilter": ...}`` strictly causally."""
    v = LIB._view(data)
    fin = LIB._financial_snapshot(v, staleness_days=staleness_days)
    factors = {
        "S_IVOL_120": _f_s_ivol_120(v),
        "S_HIGH52_SMOOTH": _f_s_high52_smooth(v),
        "S_MOM_12_1": _f_s_mom_12_1(v),
        "S_TURN_TREND": _f_s_turn_trend(v),
        "S_SKEW_120": _f_s_skew_120(v),
        "S_IND_MOM_SLOW": _mixed_industry_momentum(v, 120, 240),
        "S_ROE_QUAL": _f_s_roe_qual(data, v, fin),
        "S_CFO_ACCEL": LIB.f_rev_cfo(data, _v=v, _fin=fin),
    }
    hard = LIB.compute_hard_filter(data, staleness_days=staleness_days, _v=v, _fin=fin) if include_hard_filter else None
    return {"factors": factors, "hardFilter": hard}


# ── Track 1: leg weight schedule P1-P6 ─────────────────────────────────────────────────────────

def compute_leg_weight_schedule(
    leg_returns_df: pd.DataFrame,
    scheme: str,
    *,
    rebalance_every: int = 20,
    cov_annual: float = TRADING_DAYS,
    target_vol: float | None = None,
) -> dict[str, Any]:
    """Causal monthly target leg weights and total exposure for schemes ``P1``-``P6``.

    Decisions at bar ``t`` use only ``leg_returns_df.iloc[:t+1]`` (no future rows).
    Returns normalized risky-book ``weights`` (sum to 1), separate ``exposure``
    (0.35..0.95 for target-vol schemes), per-evaluation ``diagnostics`` with
    auditable fallbacks, and metadata.
    """
    key = str(scheme).strip().upper()
    if key not in SCHEMES:
        raise ValueError(f"Unknown Option B portfolio scheme: {scheme!r}")
    cfg = SCHEMES[key]
    if not isinstance(leg_returns_df, pd.DataFrame) or leg_returns_df.empty:
        raise ValueError("leg_returns_df must be a non-empty DataFrame")
    returns = leg_returns_df.astype(np.float64).replace([np.inf, -np.inf], np.nan)
    returns.columns = [str(c) for c in returns.columns]
    expected_legs = int(cfg["legs"])
    if expected_legs == 3 and len(returns.columns) == 4:
        # A single four-leg return table can feed all schemes: 3-base schemes consume the bases only.
        drop_cols = ["A4"] if "A4" in returns.columns else [returns.columns[-1]]
        returns = returns.drop(columns=drop_cols)
    columns = list(returns.columns)
    t_len = len(returns)
    n_legs = len(columns)
    if n_legs != expected_legs:
        raise ValueError(f"{key} expects {expected_legs} legs, got {n_legs}")
    satellite_col = None
    if expected_legs == 4:
        satellite_col = "A4" if "A4" in columns else columns[-1]
    base_bounds = cfg["base"]
    sat_bounds = cfg["sat"]
    lower = np.array([float((sat_bounds if c == satellite_col and sat_bounds else base_bounds)[0]) for c in columns])
    upper = np.array([float((sat_bounds if c == satellite_col and sat_bounds else base_bounds)[1]) for c in columns])
    step = max(1, int(rebalance_every))
    exposure_floor, exposure_ceiling = EXPOSURE_BOUNDS
    base_exposure = float(cfg["exposure"])
    vol_target = cfg["target_vol"] if target_vol is None else float(target_vol)
    lookback = cfg.get("lookback")

    weights_out = np.full((t_len, n_legs), np.nan, dtype=np.float64)
    exposure_out = np.full(t_len, np.nan, dtype=np.float64)
    diagnostics: list[dict[str, Any]] = []
    current_exp = base_exposure
    min_effective_obs = 20

    for t in range(0, t_len, step):
        decision_t = int(t)
        history = returns.iloc[: decision_t + 1]
        fallback_reason = None
        method = str(cfg["kind"])
        attempts: list[dict[str, Any]] = []
        if cfg["kind"] == "equal":
            w = _equal_weights(n_legs, lower, upper)
            method = "equal_weight"
        else:
            window = history.tail(int(lookback)).dropna(axis=0, how="any")
            try:
                if len(window) < min_effective_obs:
                    raise ValueError(
                        f"insufficient observations: {len(window)} < {min_effective_obs} for {method}{int(lookback)}"
                    )
                if cfg["kind"] == "invvol":
                    w = _invvol_weights(window, lower, upper)
                    method = f"invvol{int(lookback)}"
                else:
                    w, meta = _risk_parity_weights(window, lower, upper, columns, cov_annual=cov_annual)
                    method = str(meta["method"])
                    attempts = list(meta.get("attempts") or [])
            except Exception as exc:  # noqa: BLE001 - explicit audited fallback
                fallback_reason = f"{type(exc).__name__}: {exc}"
                w = _equal_weights(n_legs, lower, upper)
                method = "fallback_equal_bounded"
        w = np.asarray(w, dtype=np.float64)
        exp_val = base_exposure
        if vol_target is not None:
            hist20 = history.tail(20).dropna(axis=0, how="any")
            if len(hist20) >= 5:
                cov = hist20.cov().to_numpy(dtype=np.float64) * float(cov_annual)
                var = float(w @ cov @ w)
                sigma = math.sqrt(var) if var > 0.0 and math.isfinite(var) else float("nan")
                if math.isfinite(sigma) and sigma > 1e-12:
                    exp_val = float(np.clip(float(vol_target) / sigma, exposure_floor, exposure_ceiling))
                    method = f"{method}+vt{int(round(float(vol_target) * 100))}"
                else:
                    fallback_reason = (fallback_reason + "; " if fallback_reason else "") + "non-positive portfolio sigma"
                    exp_val = base_exposure
            else:
                fallback_reason = (fallback_reason + "; " if fallback_reason else "") + "insufficient 20d observations for target volatility"
                exp_val = base_exposure
        current_exp = float(exp_val)
        stop = min(t_len, t + step)
        weights_out[t:stop, :] = w[None, :]
        exposure_out[t:stop] = current_exp
        diagnostics.append({
            "barIndex": decision_t,
            "date": str(returns.index[decision_t]) if decision_t < len(returns.index) else None,
            "scheme": key,
            "method": method,
            "weights": {c: float(v) for c, v in zip(columns, w, strict=True)},
            "exposure": current_exp,
            "effectiveObs": int(len(window)) if cfg["kind"] != "equal" else int(len(history)),
            "fallback": fallback_reason is not None,
            "reason": fallback_reason,
            "attempts": attempts,
        })

    # Fallback if t_len=0 or gaps (step always starts at 0 so all filled unless t_len==0).
    if np.isnan(weights_out).any():
        weights_out = pd.DataFrame(weights_out, index=returns.index, columns=columns).ffill().bfill().to_numpy()
        exposure_out = pd.Series(exposure_out, index=returns.index).ffill().bfill().to_numpy()
    return {
        "scheme": key,
        "weights": pd.DataFrame(weights_out, index=returns.index, columns=columns, dtype=np.float64),
        "exposure": pd.Series(exposure_out, index=returns.index, dtype=np.float64),
        "diagnostics": diagnostics,
        "columns": columns,
        "rebalanceEvery": step,
        "targetVol": vol_target,
        "bounds": {
            "lower": {c: float(x) for c, x in zip(columns, lower, strict=True)},
            "upper": {c: float(x) for c, x in zip(columns, upper, strict=True)},
        },
        "satellite": satellite_col,
    }


# ── Strategy helpers ──────────────────────────────────────────────────────────────────────────

def _rank_scores(scores: dict[str, float]) -> list[str]:
    return [sym for sym, _ in sorted(scores.items(), key=lambda item: (-item[1], item[0]))]


def _fixed_slots(ranked_syms: list[str], held: set[str], top_n: int, buffer: int) -> list[str]:
    """Fixed Top-N slots: retain held names inside Top(top_n+buffer), then fill by rank."""
    band = ranked_syms[: int(top_n) + max(int(buffer), 0)]
    chosen: list[str] = []
    for sym in band:
        if sym in held:
            chosen.append(sym)
            if len(chosen) >= int(top_n):
                break
    chosen_set = set(chosen)
    if len(chosen) < int(top_n):
        for sym in ranked_syms:
            if sym in chosen_set:
                continue
            chosen.append(sym)
            chosen_set.add(sym)
            if len(chosen) >= int(top_n):
                break
    return chosen


def _schedule_arrays(schedule: Any, leg_names: list[str], n_bars: int,
                     default_exposure: float) -> tuple[np.ndarray, np.ndarray]:
    """Normalize a schedule dict/DataFrame into (n_bars, legs) weights and (n_bars,) exposure."""
    exposure_series = None
    if schedule is None:
        wdf = pd.DataFrame(index=pd.RangeIndex(n_bars), columns=leg_names, dtype=np.float64)
        wdf[:] = 1.0 / max(len(leg_names), 1)
        return wdf.to_numpy(dtype=np.float64), np.full(n_bars, float(default_exposure))
    if isinstance(schedule, dict):
        wdf = schedule.get("weights")
        exposure_series = schedule.get("exposure")
    else:
        wdf = schedule
    if not isinstance(wdf, pd.DataFrame):
        wdf = pd.DataFrame(wdf, columns=leg_names)
    wdf = wdf.reindex(columns=leg_names).astype(np.float64)
    # Positional alignment when length matches; otherwise require an integer bar index.
    if len(wdf) == n_bars:
        wdf = wdf.reset_index(drop=True)
    else:
        idx = wdf.index
        integer_index = isinstance(idx, pd.RangeIndex) or pd.api.types.is_integer_dtype(idx)
        if not integer_index:
            raise ValueError(
                f"weight_schedule length {len(wdf)} does not match panel bars {n_bars} and its index "
                f"({type(idx).__name__}) is not an integer bar index; pass a full-length positional or integer-indexed schedule"
            )
        wdf = wdf.reindex(range(n_bars))
        if wdf.isna().all(axis=1).all():
            raise ValueError("weight_schedule integer index has no overlap with panel bar indices")
        wdf = wdf.ffill().bfill()
    if isinstance(exposure_series, pd.Series):
        exp_arr = np.array(exposure_series.to_numpy(dtype=np.float64), copy=True)
        if len(exp_arr) != n_bars:
            idx = exposure_series.index
            integer_index = isinstance(idx, pd.RangeIndex) or pd.api.types.is_integer_dtype(idx)
            if not integer_index:
                raise ValueError(
                    f"exposure_schedule length {len(exp_arr)} does not match panel bars {n_bars} and its index "
                    f"({type(idx).__name__}) is not an integer bar index"
                )
            exp_series = exposure_series.reindex(range(n_bars))
            if exp_series.isna().all():
                raise ValueError("exposure_schedule integer index has no overlap with panel bar indices")
            exp_arr = exp_series.ffill().bfill().to_numpy(dtype=np.float64)
    elif exposure_series is not None:
        exp_arr = np.array(exposure_series, dtype=np.float64, copy=True)
        if len(exp_arr) != n_bars:
            if len(exp_arr) == 1:
                exp_arr = np.full(n_bars, float(exp_arr[0]), dtype=np.float64)
            else:
                raise ValueError(f"exposure_schedule length {len(exp_arr)} does not match panel bars {n_bars}")
    else:
        exp_arr = np.full(n_bars, float(default_exposure), dtype=np.float64)
    w_arr = np.array(wdf.to_numpy(dtype=np.float64), copy=True)
    for t in range(n_bars):
        if not np.isfinite(w_arr[t]).any():
            if t > 0:
                w_arr[t] = w_arr[t - 1]
            else:
                w_arr[t] = 1.0 / max(len(leg_names), 1)
        w_arr[t] = np.where(np.isfinite(w_arr[t]), w_arr[t], 0.0)
        total = float(np.clip(w_arr[t], 0.0, None).sum())
        if total > 0.0:
            w_arr[t] = np.clip(w_arr[t], 0.0, None) / total
        else:
            w_arr[t] = 1.0 / max(len(leg_names), 1)
    if not np.isfinite(exp_arr).all():
        s = pd.Series(exp_arr).ffill().bfill().fillna(float(default_exposure))
        exp_arr = s.to_numpy(dtype=np.float64)
    return w_arr, exp_arr


def _portfolio_actual_weights(ctx: Any) -> dict[str, float]:
    positions: dict[str, float] = {}
    try:
        pos_map = ctx.portfolio.positions()
    except Exception:  # noqa: BLE001
        pos_map = {}
    total = 0.0
    for sym, pos in pos_map.items():
        qty = float(getattr(pos, "qty", ctx.portfolio.position_qty(sym)))
        if qty <= 0.0:
            continue
        price = getattr(pos, "last_valid_price", None)
        if price is None or not math.isfinite(float(price)) or float(price) <= 0.0:
            price = getattr(pos, "avg_entry_price", 0.0)
        value = qty * float(price or 0.0)
        positions[sym] = value
        total += value
    try:
        equity = float(ctx.portfolio.equity)
    except Exception:  # noqa: BLE001
        try:
            equity = float(ctx._engine.current_equity())
        except Exception:  # noqa: BLE001
            equity = total
    if not math.isfinite(equity) or equity <= 0.0:
        equity = max(total, 1.0)
    return {sym: val / equity for sym, val in positions.items()}


def _attribute_actual_leg_weights(
    actual: dict[str, float],
    leg_targets: dict[str, dict[str, float]],
    leg_weights: dict[str, float],
    leg_names: list[str],
) -> tuple[dict[str, float], float]:
    """Attribute current stock holdings back to legs using each leg's target composition shares."""
    actual_exposure = float(sum(actual.values()))
    if actual_exposure <= 1e-12:
        return {name: 0.0 for name in leg_names}, actual_exposure
    contrib: dict[tuple[str, str], float] = {}
    for name in leg_names:
        w_leg = max(float(leg_weights.get(name, 0.0)), 0.0)
        for sym, inner in (leg_targets.get(name) or {}).items():
            contrib[(sym, name)] = w_leg * float(inner)
    total_fallback = sum(max(float(leg_weights.get(name, 0.0)), 0.0) for name in leg_names)
    if total_fallback > 1e-12:
        fallback = {name: max(float(leg_weights.get(name, 0.0)), 0.0) / total_fallback for name in leg_names}
    else:
        fallback = {name: 1.0 / max(len(leg_names), 1) for name in leg_names}
    raw = {name: 0.0 for name in leg_names}
    for sym, actual_w in actual.items():
        shares = {name: max(float(contrib.get((sym, name), 0.0)), 0.0) for name in leg_names}
        share_sum = sum(shares.values())
        if share_sum > 1e-12:
            for name in leg_names:
                raw[name] += actual_w * shares[name] / share_sum
        else:
            for name in leg_names:
                raw[name] += actual_w * fallback[name]
    return {name: raw[name] / actual_exposure for name in leg_names}, actual_exposure


class MultiLegPortfolioStrategy:
    """Stock-level aggregated multi-leg strategy for Quant ``ClockEngine``.

    Each leg applies its own fixed-slot Top-N / buffer selection on its own
    rebalance cadence.  The monthly causal leg-weight schedule is then consumed
    to aggregate target weights across legs; overlapping symbols are netted
    into a single target weight.  Rebalances are emitted only on monthly weight
    drift (>3% any leg or >5% total exposure) or when a component leg changes
    its selection, with a 25bp non-liquidation individual dead band.
    """

    def __init__(
        self,
        legs: list[dict[str, Any]],
        weight_schedule: Any = None,
        *,
        rebalance_every: int = 20,
        weight_drift_threshold: float = 0.03,
        exposure_change_threshold: float = 0.05,
        individual_deadband: float = 0.0025,
        invest: float = 0.95,
    ) -> None:
        if not legs:
            raise ValueError("MultiLegPortfolioStrategy requires at least one leg")
        self.legs = []
        names: set[str] = set()
        for leg in legs:
            name = str(leg.get("name") or "").strip()
            if not name or name in names:
                raise ValueError("Each leg requires a unique non-empty name")
            names.add(name)
            self.legs.append({
                "name": name,
                "signal": str(leg.get("signal") or "signal"),
                "top_n": int(leg.get("top_n", 20)),
                "buffer": int(leg.get("buffer", 30)),
                "rebalance_every": int(leg.get("rebalance_every", 10)),
            })
        self.leg_names = [leg["name"] for leg in self.legs]
        self.weight_schedule = weight_schedule
        self.rebalance_every = int(rebalance_every)
        self.weight_drift_threshold = float(weight_drift_threshold)
        self.exposure_change_threshold = float(exposure_change_threshold)
        self.individual_deadband = float(individual_deadband)
        self.invest = float(invest)
        self._reset()

    def _reset(self) -> None:
        self._leg_chosen: dict[str, list[str]] = {name: [] for name in self.leg_names}
        self._leg_last_rebalance: dict[str, int | None] = {name: None for name in self.leg_names}
        self._current_leg_weights: dict[str, float] | None = None
        self._current_exposure: float | None = None
        self._next_weight_eval: int | None = None
        self._initialized = False
        self.snapshots: list[dict[str, Any]] = []
        self.rebalance_count = 0
        self.submitted_orders_calls = 0
        self.last_targets: dict[str, float] = {}
        self.schedule_arrays: tuple[np.ndarray, np.ndarray] | None = None

    def on_start(self, ctx: Any) -> None:
        self._reset()
        n_bars = None
        try:
            n_bars = int(ctx._engine.data.n_bars)
        except Exception:  # noqa: BLE001
            n_bars = None
        if n_bars is None:
            if isinstance(self.weight_schedule, dict):
                wdf = self.weight_schedule.get("weights")
                n_bars = len(wdf) if wdf is not None else 0
            elif isinstance(self.weight_schedule, pd.DataFrame):
                n_bars = len(self.weight_schedule)
            else:
                n_bars = 0
        if n_bars <= 0:
            n_bars = 1
        self.schedule_arrays = _schedule_arrays(self.weight_schedule, self.leg_names, n_bars, self.invest)

    def _schedule_at(self, t: int) -> tuple[dict[str, float], float]:
        if self.schedule_arrays is None:
            self.on_start(None)
        w_arr, exp_arr = self.schedule_arrays  # type: ignore[misc]
        idx = min(max(int(t), 0), len(exp_arr) - 1)
        return {name: float(w_arr[idx, j]) for j, name in enumerate(self.leg_names)}, float(exp_arr[idx])

    def _select_legs(self, ctx: Any, t: int) -> tuple[bool, dict[str, dict[str, float]]]:
        any_changed = False
        leg_targets: dict[str, dict[str, float]] = {}
        for leg in self.legs:
            name = leg["name"]
            last = self._leg_last_rebalance[name]
            due = last is None or (t - int(last)) >= leg["rebalance_every"]
            if due:
                try:
                    scores = ctx.signals.cross_section(leg["signal"])
                except Exception:  # noqa: BLE001
                    scores = {}
                scores = {str(k): float(v) for k, v in (scores or {}).items() if math.isfinite(float(v))}
                if scores:
                    ranked = _rank_scores(scores)
                    prev = set(self._leg_chosen[name])
                    chosen = _fixed_slots(ranked, prev, leg["top_n"], leg["buffer"])
                    if set(chosen) != prev:
                        any_changed = True
                    self._leg_chosen[name] = chosen
                    self._leg_last_rebalance[name] = t
            leg_targets[name] = {sym: 1.0 / max(len(self._leg_chosen[name]), 1)
                                 for sym in self._leg_chosen[name]}
        return any_changed, leg_targets

    def on_bars(self, ctx: Any, bars: Any) -> None:
        if getattr(ctx._engine, "_warmup_mode", False):
            return
        t = int(ctx.bar_index)
        if self.schedule_arrays is None:
            self.on_start(ctx)
        leg_changed, leg_targets = self._select_legs(ctx, t)

        weight_trigger = False
        drift = 0.0
        exp_change = 0.0
        sched_w, sched_exp = self._schedule_at(t)
        actual = _portfolio_actual_weights(ctx)
        attribution_w = self._current_leg_weights if self._current_leg_weights is not None else sched_w
        actual_leg_w, actual_exposure = _attribute_actual_leg_weights(
            actual, leg_targets, attribution_w, self.leg_names,
        )
        if actual_exposure > 1e-12:
            drift = max(abs(actual_leg_w[name] - sched_w[name]) for name in self.leg_names)
        elif self._current_leg_weights is not None:
            drift = max(abs(sched_w[name] - self._current_leg_weights.get(name, 0.0))
                        for name in self.leg_names)
        agreed_eval = self._next_weight_eval is None or t >= self._next_weight_eval
        if agreed_eval:
            self._next_weight_eval = t + self.rebalance_every
            if self._current_leg_weights is None:
                self._current_leg_weights = dict(sched_w)
                self._current_exposure = sched_exp
                weight_trigger = True
            else:
                if actual_exposure <= 1e-12:
                    drift = max(abs(sched_w[name] - self._current_leg_weights.get(name, 0.0))
                                for name in self.leg_names)
                prev_exp = float(self._current_exposure or 0.0)
                exp_change = abs(sched_exp - prev_exp)
                if actual_exposure > 1e-12:
                    exp_change = max(exp_change, abs(actual_exposure - sched_exp))
                weight_trigger = (drift > self.weight_drift_threshold
                                  or exp_change > self.exposure_change_threshold)
                if weight_trigger:
                    self._current_leg_weights = dict(sched_w)
                    self._current_exposure = sched_exp
        if self._current_leg_weights is None:
            self._current_leg_weights = dict(sched_w)
            self._current_exposure = sched_exp
            weight_trigger = True

        need = bool((not self._initialized) or leg_changed or weight_trigger)
        submitted: dict[str, float] = {}
        skipped: list[str] = []
        current_w = {name: float((self._current_leg_weights or {}).get(name, 0.0)) for name in self.leg_names}
        exposure = float(self._current_exposure if self._current_exposure is not None else self.invest)

        if need:
            aggregate: dict[str, float] = {}
            for name in self.leg_names:
                w_leg = current_w[name] * exposure
                for sym, inner in leg_targets[name].items():
                    aggregate[sym] = aggregate.get(sym, 0.0) + w_leg * inner
            all_symbols = set(aggregate) | set(actual)
            for sym in sorted(all_symbols):
                target = float(aggregate.get(sym, 0.0))
                cur = float(actual.get(sym, 0.0))
                if target <= 0.0:
                    submitted[sym] = 0.0
                elif cur > 0.0 and abs(target - cur) < self.individual_deadband:
                    skipped.append(sym)
                else:
                    submitted[sym] = target
            if submitted:
                ctx.broker.rebalance_weights(submitted, tag="rebalance", close_missing=False)
                self.submitted_orders_calls += 1
                self.rebalance_count += 1
            self.last_targets = dict(aggregate)
            self._initialized = True

        self.snapshots.append({
            "barIndex": t,
            "barDate": str(getattr(ctx, "bar_date", "")) if hasattr(ctx, "bar_date") else None,
            "legWeights": current_w,
            "targetLegWeights": dict(sched_w),
            "actualLegWeights": dict(actual_leg_w),
            "actualExposure": float(actual_exposure),
            "exposure": exposure,
            "targetExposure": float(sched_exp),
            "legTargets": leg_targets,
            "legTrigger": bool(leg_changed),
            "weightTrigger": bool(weight_trigger),
            "weightEvalDue": bool(agreed_eval),
            "drift": float(drift),
            "exposureChange": float(exp_change),
            "triggered": bool(need),
            "rebalanced": bool(submitted),
            "submittedTargets": submitted,
            "skippedDeadband": skipped,
            "actualWeights": actual,
            "aggregateTargets": dict(self.last_targets) if need else None,
        })


class LowTurnoverSignalStrategy:
    """Fixed Top-N slot strategy with buffer and optional held-name sticky bonus."""

    def __init__(
        self,
        *,
        top_n: int = 20,
        buffer: int = 60,
        rebalance_every: int = 20,
        invest: float = 0.95,
        sticky_sigma: float = 0.0,
        signal_name: str = "signal",
    ) -> None:
        self.top_n = int(top_n)
        self.buffer = int(buffer)
        self.rebalance_every = int(rebalance_every)
        self.invest = float(invest)
        self.sticky_sigma = float(sticky_sigma)
        self.signal_name = str(signal_name)
        self._last_rebalance: int | None = None
        self._chosen: list[str] = []
        self._held_at_last: set[str] = set()
        self.last_adjusted_scores: dict[str, float] = {}
        self.snapshots: list[dict[str, Any]] = []

    def on_start(self, ctx: Any) -> None:
        self._last_rebalance = None
        self._chosen = []
        self._held_at_last = set()
        self.last_adjusted_scores = {}
        self.snapshots = []

    def _held(self, ctx: Any) -> set[str]:
        try:
            return {sym for sym, pos in ctx.portfolio.positions().items()
                    if float(getattr(pos, "qty", ctx.portfolio.position_qty(sym))) > 0.0}
        except Exception:  # noqa: BLE001
            return {sym for sym in self._chosen if ctx.portfolio.position_qty(sym) > 0.0}

    def on_bars(self, ctx: Any, bars: Any) -> None:
        if getattr(ctx._engine, "_warmup_mode", False):
            return
        t = int(ctx.bar_index)
        if self._last_rebalance is not None and (t - self._last_rebalance) < self.rebalance_every:
            return
        scores_raw = ctx.signals.cross_section(self.signal_name)
        scores = {str(k): float(v) for k, v in (scores_raw or {}).items() if math.isfinite(float(v))}
        if not scores:
            return
        held = self._held(ctx)
        adjusted = dict(scores)
        if self.sticky_sigma != 0.0 and len(scores) >= 2:
            std = float(np.std(np.asarray(list(scores.values()), dtype=np.float64), ddof=1))
            if math.isfinite(std) and std > 0.0:
                bonus = self.sticky_sigma * std
                for sym in held:
                    if sym in adjusted:
                        adjusted[sym] = adjusted[sym] + bonus
        self.last_adjusted_scores = adjusted
        ranked = _rank_scores(adjusted)
        chosen = _fixed_slots(ranked, held, self.top_n, self.buffer)
        if not chosen:
            return
        self._chosen = chosen
        self._held_at_last = set(held)
        self._last_rebalance = t
        weight = self.invest / len(chosen)
        targets = {sym: weight for sym in chosen}
        ctx.broker.rebalance_weights(targets, tag="rebalance", close_missing=True)
        self.snapshots.append({
            "barIndex": t,
            "chosen": list(chosen),
            "heldBefore": sorted(held),
            "adjustedScores": dict(adjusted),
            "targets": dict(targets),
        })


# ── Top-N uniqueness diagnostics ───────────────────────────────────────────────────────────────

def top_n_uniqueness_diagnostics(
    signal: Any,
    member: Any,
    rebalance_indices: Any,
    top_n: int = 20,
    *,
    dates: Any = None,
) -> dict[str, Any]:
    """Unique score count / tie diagnostics for Top-N selections across rebalances + latest cross-section."""
    if isinstance(signal, pd.DataFrame):
        arr = signal.to_numpy(dtype=np.float64)
        col_dates = list(signal.index)
    else:
        arr = np.asarray(signal, dtype=np.float64)
        col_dates = list(dates) if dates is not None else None
    if isinstance(member, pd.DataFrame):
        mask = member.to_numpy(dtype=bool)
    else:
        mask = np.asarray(member, dtype=bool)
    if arr.ndim != 2 or mask.shape != arr.shape:
        raise ValueError("signal and member must be matching 2D (T, N) objects")
    t_len = arr.shape[0]
    n = max(1, int(top_n))

    def _row_diag(bar: int) -> dict[str, Any]:
        bar = int(max(0, min(bar, t_len - 1)))
        row = arr[bar]
        ok = mask[bar] & np.isfinite(row)
        idx = np.flatnonzero(ok)
        eligible_n = int(len(idx))
        if eligible_n:
            order = idx[np.lexsort((np.asarray(range(len(row)))[idx], -row[idx]))]
            selected = order[: min(n, eligible_n)]
            values = row[selected]
            unique_vals = len(set(float(v) for v in values))
            unique_count = int(unique_vals)
            selected_n = int(len(selected))
            tie_rate = float(1.0 - unique_count / selected_n) if selected_n else 0.0
            duplicate_groups = int(selected_n - unique_count)
            top_min = float(values.min()) if selected_n else None
            top_max = float(values.max()) if selected_n else None
        else:
            selected_n = 0
            unique_count = 0
            tie_rate = 0.0
            duplicate_groups = 0
            top_min = top_max = None
        return {
            "barIndex": bar,
            "date": str(col_dates[bar]) if col_dates is not None and bar < len(col_dates) else None,
            "eligible": eligible_n,
            "selected": selected_n,
            "uniqueScores": unique_count,
            "duplicateSlots": duplicate_groups,
            "tieRate": tie_rate,
            "topMin": top_min,
            "topMax": top_max,
        }

    idxs = [int(i) for i in (rebalance_indices if rebalance_indices is not None else []) if 0 <= int(i) < t_len]
    per = [_row_diag(i) for i in idxs]
    latest = _row_diag(t_len - 1)
    selected_counts = [item["uniqueScores"] for item in per if item["selected"] > 0]
    if selected_counts:
        median_unique = float(np.median(np.asarray(selected_counts, dtype=np.float64)))
        min_unique = int(min(selected_counts))
        max_unique = int(max(selected_counts))
        mean_tie = float(np.mean([item["tieRate"] for item in per if item["selected"] > 0]))
    else:
        median_unique = float(latest["uniqueScores"])
        min_unique = int(latest["uniqueScores"])
        max_unique = int(latest["uniqueScores"])
        mean_tie = float(latest["tieRate"])
    return {
        "topN": n,
        "rebalance": per,
        "latest": latest,
        "medianUnique": median_unique,
        "minUnique": min_unique,
        "maxUnique": max_unique,
        "meanTieRate": mean_tie,
        "passesMedianAtLeastTopN": bool(median_unique >= min(n, max(1, int(np.median([x["selected"] for x in per])))) if per else latest["uniqueScores"] >= min(n, latest["selected"] or n)),
    }


# ── G07 Option B perturbation check ────────────────────────────────────────────────────────────

def _compare_prefix(a: np.ndarray, b: np.ndarray, stop: int) -> dict[str, Any]:
    aa = np.asarray(a, dtype=np.float64)[:stop]
    bb = np.asarray(b, dtype=np.float64)[:stop]
    exact, mismatches = LIB._bit_equal(aa, bb)
    with np.errstate(invalid="ignore"):
        diff = np.where(np.isfinite(aa) & np.isfinite(bb), np.abs(aa - bb), 0.0)
    return {
        "exact": bool(exact),
        "mismatches": int(mismatches),
        "maxAbsDiff": float(np.max(diff)) if diff.size else 0.0,
        "checkedCells": int(aa.size),
    }


def g07_option_b_check(
    panel_800: Any,
    panel_300: Any,
    leg_returns_df: pd.DataFrame,
    *,
    cutoff_index: int | None = None,
    cutoff_date: str | None = None,
    seed: int = 20261223,
    schemes: tuple[str, ...] | list[str] = ("P1", "P2", "P3", "P4", "P5", "P6"),
    rebalance_every: int = 20,
    cov_annual: float = TRADING_DAYS,
    staleness_days: float = LIB.FIN_STALENESS_DAYS,
) -> dict[str, Any]:
    """Perturb everything after cutoff and verify bit-exact prefixes for A4/SLOW_V2/HARD_FILTER/P1-P6."""
    labels_800 = panel_800.dates if hasattr(panel_800, "dates") else pd.to_datetime(panel_800.labels, unit="ms", utc=True)
    t_len = len(labels_800)
    if cutoff_index is None:
        if cutoff_date is not None:
            matches = [i for i, day in enumerate(labels_800) if str(pd.Timestamp(day).date()) <= str(cutoff_date)[:10]]
            if not matches:
                raise ValueError(f"No bar on or before cutoff_date {cutoff_date!r}")
            cutoff_index = matches[-1]
        else:
            cutoff_index = max(0, min(t_len - 1, int(t_len * 0.7)))
    cutoff_index = max(0, min(int(cutoff_index), t_len - 1))
    stop = cutoff_index + 1
    rng = np.random.default_rng(seed)

    pert_800 = LIB._perturb_panel_after(panel_800, cutoff_index, seed=seed)
    pert_300 = LIB._perturb_panel_after(panel_300, cutoff_index, seed=seed + 1)

    a4_orig = compute_a4_frog_pan_score(panel_300).to_numpy(dtype=np.float64)
    a4_pert = compute_a4_frog_pan_score(pert_300).to_numpy(dtype=np.float64)
    a4_report = _compare_prefix(a4_orig, a4_pert, stop)

    slow_orig = compute_slow_v2_factors(panel_800, staleness_days=staleness_days)
    slow_pert = compute_slow_v2_factors(pert_800, staleness_days=staleness_days)
    factor_reports: dict[str, Any] = {}
    factors_exact = True
    for name in SLOW_V2_NAMES:
        rep = _compare_prefix(
            slow_orig["factors"][name].to_numpy(dtype=np.float64),
            slow_pert["factors"][name].to_numpy(dtype=np.float64),
            stop,
        )
        factor_reports[name] = rep
        factors_exact &= bool(rep["exact"])
    hard_a = slow_orig.get("hardFilter")
    hard_b = slow_pert.get("hardFilter")
    if hard_a is None or hard_b is None:
        hard_report = {"exact": True, "skipped": True, "excludeMismatches": 0, "reasonsExact": True}
        hard_exact = True
    else:
        ex_a = np.asarray(hard_a["exclude"], dtype=bool)[:stop]
        ex_b = np.asarray(hard_b["exclude"], dtype=bool)[:stop]
        hmis = int(np.sum(ex_a != ex_b))
        reasons_exact = all(
            LIB._bit_equal(
                np.asarray(hard_a["reasons"][key], dtype=np.float64)[:stop],
                np.asarray(hard_b["reasons"][key], dtype=np.float64)[:stop],
            )[0]
            for key in hard_a["reasons"]
        )
        hard_exact = hmis == 0 and reasons_exact
        hard_report = {"exact": bool(hard_exact), "skipped": False,
                       "excludeMismatches": hmis, "reasonsExact": bool(reasons_exact)}

    returns = leg_returns_df.astype(np.float64).copy()
    leg_stop = min(stop, len(returns))
    if leg_stop < len(returns):
        shape = (len(returns) - leg_stop, returns.shape[1])
        noise = rng.uniform(0.2, 3.0, size=shape) * rng.choice([-1.0, 1.0], size=shape)
        returns.iloc[leg_stop:, :] = returns.iloc[leg_stop:, :].to_numpy() * noise + rng.normal(0.0, 0.05, size=shape)
    leg_reports: dict[str, Any] = {}
    legs_exact = True
    for scheme in schemes:
        orig = compute_leg_weight_schedule(leg_returns_df, scheme, rebalance_every=rebalance_every, cov_annual=cov_annual)
        pert = compute_leg_weight_schedule(returns, scheme, rebalance_every=rebalance_every, cov_annual=cov_annual)
        w_rep = _compare_prefix(orig["weights"].to_numpy(dtype=np.float64),
                                pert["weights"].to_numpy(dtype=np.float64), leg_stop)
        e_rep = _compare_prefix(orig["exposure"].to_numpy(dtype=np.float64),
                                pert["exposure"].to_numpy(dtype=np.float64), leg_stop)
        exact = bool(w_rep["exact"] and e_rep["exact"])
        leg_reports[str(scheme).upper()] = {"exact": exact, "weights": w_rep, "exposure": e_rep}
        legs_exact &= exact

    passed = bool(a4_report["exact"] and factors_exact and hard_exact and legs_exact)
    return {
        "passed": passed,
        "cutoffIndex": int(cutoff_index),
        "cutoffDate": str(pd.Timestamp(labels_800[cutoff_index]).date()),
        "a4": a4_report,
        "slowV2": factor_reports,
        "slowV2Exact": bool(factors_exact),
        "hardFilter": hard_report,
        "legs": leg_reports,
        "legsExact": bool(legs_exact),
        "perturbation": {
            "seed": int(seed),
            "scope": "OHLCV+turnover+mp/mv+corporate_actions+financials+st+industry+leg_returns after cutoff",
            "panelBarsAfterCutoff": int(max(0, t_len - stop)),
            "legReturnRowsAfterCutoff": int(max(0, len(returns) - leg_stop)),
        },
    }
