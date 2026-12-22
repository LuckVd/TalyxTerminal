"""Reusable causal multi-factor library for the QAC-1212 pre-registered study.

Every function here is pure and path-free: it accepts either a Quant ``SignalCodeData`` view
(inside a ``compute(data)`` signal) or a ``SignalPanel`` directly and returns aligned pandas
objects indexed by the panel's dates/columns.  All rolling windows are backward-looking and all
point-in-time financial / ST facts are gated by ``knownAt <= close_times[t]``.

Factor families and exact definitions are pre-registered in
``docs/quant-multifactor-preregistration.md``.  Do not tune windows or signs after seeing
out-of-sample results.
"""
from __future__ import annotations

import copy
import math
import warnings
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

TRADING_DAYS = 252
FIN_STALENESS_DAYS = 270
DAY_MS = 86_400_000

# Pre-registered lookbacks / minimum valid observations.
OVN_WINDOW = 20
IVOL_WINDOW = 60
IVOL_MIN = 40
VP_WINDOW = 20
VP_MIN = 15
HIGH_WINDOW = 250
HIGH_MIN = 125
TURN_SHORT = 20
TURN_LONG = 120
TURN_LONG_MIN = 60
SKEW_WINDOW = 60
SKEW_MIN = 40
IND_MOM_SHORT = 60
IND_MOM_LONG = 120

FACTOR_NAMES: tuple[str, ...] = (
    "F_OVN_INTRA",
    "F_IVOL",
    "F_VP_CORR",
    "F_HIGH52",
    "F_ABNORM_TURN",
    "F_SKEW",
    "F_IND_MOM",
    "F_NP_ACCEL",
    "F_ROE_DELTA",
    "F_REV_CFO",
)

_CN_ST_METRICS = frozenset({
    "PARENT_NETPROFIT_TTM",
    "PARENT_NETPROFIT",
    "MGJYXJJE_TTM",
    "BASIC_EPS_TTM",
    "BPS",
    "YOYNI",
    "WEIGHTAVG_ROE_TTM",
    "YOYOR",
})


def _suppress():
    return warnings.catch_warnings()


def _to_ms(value: Any) -> int | None:
    """Accept millisecond integers or Market nanosecond decimal strings; return milliseconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, np.integer)):
        number = int(value)
        return number // 1_000_000 if number >= 10**14 else number
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            number = int(text)
            return number // 1_000_000 if number >= 10**14 else number
    return None


def _short_metric(metric: Any) -> str:
    text = str(metric or "").strip().upper()
    return text.split(":")[-1] if text else ""


def _as_frame(value: Any, dates: pd.DatetimeIndex, columns: list[str]) -> pd.DataFrame | None:
    if value is None:
        return None
    if isinstance(value, pd.DataFrame):
        frame = value.reindex(index=dates, columns=columns)
    elif isinstance(value, pd.Series):
        frame = pd.DataFrame([value.reindex(columns).tolist()] * len(dates), index=dates, columns=columns)
    else:
        arr = np.asarray(value)
        if arr.ndim == 1:
            arr = np.broadcast_to(arr, (len(dates), len(columns)))
        frame = pd.DataFrame(arr, index=dates, columns=columns)
    out = frame.apply(pd.to_numeric, errors="coerce").astype(np.float64)
    out = out.replace([np.inf, -np.inf], np.nan)
    return out


@dataclass
class _View:
    dates: pd.DatetimeIndex
    columns: list[str]
    close: pd.DataFrame
    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    volume: pd.DataFrame
    amount: pd.DataFrame
    industry: pd.DataFrame | None
    shares: pd.DataFrame | None
    financials: dict[str, list[dict[str, Any]]]
    st: pd.DataFrame | None
    close_times: np.ndarray
    member: np.ndarray


def _view(data: Any) -> _View:
    dates = pd.DatetimeIndex(data.dates)
    columns = list(data.columns)
    fields = getattr(data, "fields", None)
    if isinstance(fields, dict):
        # SignalPanel
        close = _as_frame(fields["close"], dates, columns)
        open_ = _as_frame(fields["open"], dates, columns)
        high = _as_frame(fields["high"], dates, columns)
        low = _as_frame(fields["low"], dates, columns)
        volume = _as_frame(fields.get("volume", np.full((len(dates), len(columns)), np.nan)), dates, columns)
        if hasattr(data, "derived"):
            try:
                amount = _as_frame(data.derived("amount"), dates, columns)
            except Exception:  # noqa: BLE001
                amount = None
        else:
            amount = None
        if amount is None:
            turnover = fields.get("turnover")
            fallback = close.to_numpy() * volume.to_numpy()
            if turnover is not None:
                turn = _as_frame(turnover, dates, columns).to_numpy()
                amount = pd.DataFrame(np.where(np.isfinite(turn) & (turn > 0), turn, fallback),
                                      index=dates, columns=columns)
            else:
                amount = pd.DataFrame(fallback, index=dates, columns=columns)
        raw_industry = getattr(data, "industry", None)
        industry = (pd.DataFrame(raw_industry).reindex(index=dates, columns=columns)
                    if isinstance(raw_industry, pd.DataFrame) else None)
        shares = getattr(data, "shares", None)
        shares_frame = _as_frame(shares, dates, columns) if shares is not None else None
        financials = getattr(data, "financials", None) or {}
        st = getattr(data, "st", None)
        close_times = np.asarray(data.close_times, dtype=np.int64)
    else:
        # SignalCodeData-like read-only view
        close = _as_frame(data.close, dates, columns)
        open_ = _as_frame(data.open, dates, columns)
        high = _as_frame(data.high, dates, columns)
        low = _as_frame(data.low, dates, columns)
        volume = _as_frame(data.volume, dates, columns)
        amount = _as_frame(getattr(data, "amount", None), dates, columns)
        if amount is None:
            amount = pd.DataFrame(close.to_numpy() * volume.to_numpy(), index=dates, columns=columns)
        raw_industry = getattr(data, "industry", None)
        industry = (pd.DataFrame(raw_industry).reindex(index=dates, columns=columns)
                    if isinstance(raw_industry, pd.DataFrame) else None)
        raw_shares = getattr(data, "shares", None)
        shares_frame = _as_frame(raw_shares, dates, columns) if raw_shares is not None else None
        financials = getattr(data, "financials", None) or {}
        st = getattr(data, "st", None)
        close_times = np.asarray(getattr(data, "close_times", dates.as_unit("ms").asi8), dtype=np.int64)
    raw_member = getattr(data, "member", None)
    if isinstance(raw_member, pd.DataFrame):
        member = raw_member.reindex(index=dates, columns=columns).fillna(False).to_numpy(dtype=bool)
    elif raw_member is not None:
        member = np.asarray(raw_member, dtype=bool)
    else:
        member = np.ones((len(dates), len(columns)), dtype=bool)
    if member.shape != (len(dates), len(columns)):
        member = np.ones((len(dates), len(columns)), dtype=bool)
    return _View(
        dates=dates,
        columns=columns,
        close=close,
        open=open_,
        high=high,
        low=low,
        volume=volume,
        amount=amount,
        industry=industry,
        shares=shares_frame,
        financials={str(k): list(v or []) for k, v in financials.items()} if isinstance(financials, dict) else {},
        st=st if isinstance(st, pd.DataFrame) else None,
        close_times=close_times,
        member=member,
    )


def _frame(arr: np.ndarray, view: _View) -> pd.DataFrame:
    arr = np.asarray(arr, dtype=np.float64)
    arr = np.where(np.isfinite(arr), arr, np.nan)
    return pd.DataFrame(arr, index=view.dates, columns=view.columns)


def _member_frame(view: _View) -> pd.DataFrame:
    return pd.DataFrame(view.member, index=view.dates, columns=view.columns)


def _mask_member(frame: pd.DataFrame, view: _View) -> pd.DataFrame:
    return frame.where(_member_frame(view))


def _as_member(member: Any, index: pd.Index, columns: list[str]) -> np.ndarray | None:
    if member is None:
        return None
    if isinstance(member, pd.DataFrame):
        arr = member.reindex(index=index, columns=columns).fillna(False).to_numpy(dtype=bool)
    else:
        arr = np.asarray(member, dtype=bool)
    if arr.shape != (len(index), len(columns)):
        raise ValueError(f"member mask shape {arr.shape} does not match panel {(len(index), len(columns))}")
    return arr


def cs_z(frame: pd.DataFrame, member: Any = None) -> pd.DataFrame:
    """Cross-sectional z-score per row over current member cells only (non-member cells stay NaN)."""
    arr = np.asarray(frame, dtype=np.float64)
    arr = np.where(np.isfinite(arr), arr, np.nan)
    mask = _as_member(member, frame.index, list(frame.columns))
    if mask is not None:
        arr = np.where(mask, arr, np.nan)
    with _suppress():
        warnings.simplefilter("ignore", RuntimeWarning)
        mu = np.nanmean(arr, axis=1, keepdims=True)
        sd = np.nanstd(arr, axis=1, ddof=1, keepdims=True)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where(np.isfinite(sd) & (sd > 0.0), (arr - mu) / sd,
                       np.where(np.isfinite(arr), 0.0, np.nan))
    if mask is not None:
        out = np.where(mask, out, np.nan)
    return pd.DataFrame(out, index=frame.index, columns=frame.columns)


def _safe_log_ratio(numerator: pd.DataFrame, denominator: pd.DataFrame) -> pd.DataFrame:
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = numerator.to_numpy(dtype=np.float64) / denominator.to_numpy(dtype=np.float64)
        out = np.where((numerator.to_numpy() > 0) & (denominator.to_numpy() > 0), np.log(ratio), np.nan)
    return pd.DataFrame(out, index=numerator.index, columns=numerator.columns)


# ── A group: daily price/volume microstructure proxies ─────────────────────────────────────────

def f_ovn_intra(data: Any, *, _view_obj: _View | None = None) -> pd.DataFrame:
    """F_OVN_INTRA = z(sum_20d(log(open/prev_close))) - z(sum_20d(log(close/open)))."""
    v = _view_obj or _view(data)
    prev = v.close.shift(1)
    overnight = _safe_log_ratio(v.open, prev)
    intraday = _safe_log_ratio(v.close, v.open)
    ovn_sum = overnight.rolling(OVN_WINDOW, min_periods=OVN_WINDOW).sum()
    intra_sum = intraday.rolling(OVN_WINDOW, min_periods=OVN_WINDOW).sum()
    return cs_z(ovn_sum, v.member) - cs_z(intra_sum, v.member)


def f_ivol(data: Any, *, _view_obj: _View | None = None) -> pd.DataFrame:
    """F_IVOL = -std(residuals of 60d causal rolling OLS of stock return on equal-weight pool return)."""
    v = _view_obj or _view(data)
    ret = v.close / v.close.shift(1) - 1.0
    ret = ret.replace([np.inf, -np.inf], np.nan)
    ret_arr = ret.to_numpy(dtype=np.float64)
    member = v.member
    valid_pool = member & np.isfinite(ret_arr)
    counts = valid_pool.sum(axis=1).astype(np.float64)
    sums = np.where(valid_pool, ret_arr, 0.0).sum(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        pool_arr = np.where(counts > 0.0, sums / np.maximum(counts, 1.0), np.nan)
    x = np.broadcast_to(pool_arr[:, None], ret.shape)
    y = ret_arr
    valid = np.isfinite(x) & np.isfinite(y)
    X = pd.DataFrame(np.where(valid, x, np.nan), index=v.dates, columns=v.columns)
    Y = pd.DataFrame(np.where(valid, y, np.nan), index=v.dates, columns=v.columns)
    roll = lambda frame: frame.rolling(IVOL_WINDOW, min_periods=IVOL_MIN)  # noqa: E731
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
        resid_var = np.where(n > 2.0, sse / (n - 2.0), np.nan)
        std = np.sqrt(resid_var)
    return _mask_member(_frame(-std, v), v)


def f_vp_corr(data: Any, *, _view_obj: _View | None = None) -> pd.DataFrame:
    """F_VP_CORR = -0.5*z(corr_20d(close, log(vol+1))) - 0.5*z(std_20d(log(amount+1)))."""
    v = _view_obj or _view(data)
    log_vol = np.log(v.volume.clip(lower=0.0) + 1.0)
    corr = v.close.rolling(VP_WINDOW, min_periods=VP_MIN).corr(log_vol)
    log_amt = np.log(v.amount.clip(lower=0.0) + 1.0)
    std_amt = log_amt.rolling(VP_WINDOW, min_periods=VP_MIN).std(ddof=1)
    return _mask_member(-0.5 * cs_z(corr, v.member) - 0.5 * cs_z(std_amt, v.member), v)


def f_high52(data: Any, *, _view_obj: _View | None = None) -> pd.DataFrame:
    """F_HIGH52 = close / max_250d(high) (125-bar minimum history)."""
    v = _view_obj or _view(data)
    roll_max = v.high.rolling(HIGH_WINDOW, min_periods=HIGH_MIN).max()
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where(roll_max.to_numpy() > 0.0,
                       v.close.to_numpy() / roll_max.to_numpy(), np.nan)
    return _mask_member(_frame(out, v), v)


def f_abnorm_turn(data: Any, *, _view_obj: _View | None = None) -> pd.DataFrame:
    """F_ABNORM_TURN = -log(mean_20d(amount) / mean_120d(amount))."""
    v = _view_obj or _view(data)
    short = v.amount.rolling(TURN_SHORT, min_periods=TURN_SHORT).mean()
    long = v.amount.rolling(TURN_LONG, min_periods=TURN_LONG_MIN).mean()
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where((short.to_numpy() > 0.0) & (long.to_numpy() > 0.0),
                         short.to_numpy() / long.to_numpy(), np.nan)
        out = -np.log(ratio)
    return _mask_member(_frame(out, v), v)


def f_skew(data: Any, *, _view_obj: _View | None = None) -> pd.DataFrame:
    """F_SKEW = -skew_60d(daily simple return)."""
    v = _view_obj or _view(data)
    ret = (v.close / v.close.shift(1) - 1.0).replace([np.inf, -np.inf], np.nan)
    skew = ret.rolling(SKEW_WINDOW, min_periods=SKEW_MIN).skew()
    return _mask_member(-skew, v)


# ── B group: industry / sector strength and neutralization variants ─────────────────────────────

def f_ind_mom(data: Any, *, _view_obj: _View | None = None) -> pd.DataFrame:
    """F_IND_MOM = leave-one-out industry equal-weight 60/120d mixed return minus market equal-weight."""
    v = _view_obj or _view(data)
    r60 = v.close / v.close.shift(IND_MOM_SHORT) - 1.0
    r120 = v.close / v.close.shift(IND_MOM_LONG) - 1.0
    mixed = 0.5 * r60 + 0.5 * r120
    mixed_arr = mixed.to_numpy(dtype=np.float64)
    mixed_arr = np.where(np.isfinite(mixed_arr), mixed_arr, np.nan)
    member = v.member
    member_mixed = np.where(member, mixed_arr, np.nan)
    with _suppress():
        warnings.simplefilter("ignore", RuntimeWarning)
        market = np.nanmean(member_mixed, axis=1) if member_mixed.size else np.array([])
    out = np.full(mixed_arr.shape, np.nan, dtype=np.float64)
    if v.industry is None:
        return _frame(out, v)
    labels = v.industry.reindex(index=v.dates, columns=v.columns).to_numpy(dtype=object)
    for t in range(len(v.dates)):
        row = mixed_arr[t]
        lab_row = labels[t]
        valid = np.zeros(len(v.columns), dtype=bool)
        for j, (value, label) in enumerate(zip(row, lab_row, strict=True)):
            if not member[t, j] or not np.isfinite(value) or label is None:
                continue
            if isinstance(label, float) and math.isnan(label):
                continue
            key = str(label).strip()
            if not key or key.lower() == "nan":
                continue
            valid[j] = True
        if not valid.any():
            continue
        sums: dict[str, float] = {}
        counts: dict[str, int] = {}
        for j in np.flatnonzero(valid):
            key = str(lab_row[j]).strip()
            sums[key] = sums.get(key, 0.0) + float(row[j])
            counts[key] = counts.get(key, 0) + 1
        mkt = float(market[t]) if np.isfinite(market[t]) else np.nan
        if not np.isfinite(mkt):
            continue
        for j in np.flatnonzero(valid):
            key = str(lab_row[j]).strip()
            if counts[key] > 1:
                industry_ex_self = (sums[key] - float(row[j])) / (counts[key] - 1)
                out[t, j] = industry_ex_self - mkt
    return _frame(out, v)


def neutralize_n1(values: Any, industry: Any = None, size: Any = None, member: Any = None) -> pd.DataFrame:
    """N1: strict industry + size cross-sectional neutralization (Frisch-Waugh residual), member-only."""
    from modules.quant.native import formula as F

    frame = values if isinstance(values, pd.DataFrame) else pd.DataFrame(values)
    frame = frame.astype(np.float64)
    columns = list(frame.columns)
    mask = _as_member(member, frame.index, columns)
    if mask is not None:
        frame = frame.where(pd.DataFrame(mask, index=frame.index, columns=columns))
    ind = None
    if industry is not None:
        ind = industry if isinstance(industry, pd.DataFrame) else pd.DataFrame(industry)
        ind = ind.reindex(index=frame.index, columns=frame.columns)
        if mask is not None:
            ind = ind.where(pd.DataFrame(mask, index=frame.index, columns=columns))
    sz = None
    if size is not None:
        if isinstance(size, pd.DataFrame):
            sz = size
        else:
            arr = np.asarray(size, dtype=np.float64)
            if arr.ndim == 1:
                arr = np.broadcast_to(arr, (len(frame.index), len(frame.columns)))
            sz = pd.DataFrame(arr, index=frame.index, columns=frame.columns)
        sz = sz.reindex(index=frame.index, columns=frame.columns).astype(np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            sz = np.log(sz.where(sz > 0.0))
        if mask is not None:
            sz = sz.where(pd.DataFrame(mask, index=frame.index, columns=columns))
    out = F.neutralize(frame, ind, sz)
    if mask is not None:
        out = out.where(pd.DataFrame(mask, index=frame.index, columns=columns))
    return out


def apply_neutralization(
    values: Any,
    mode: str = "N1",
    *,
    industry: Any = None,
    size: Any = None,
    industry_strength: Any = None,
    tilt_weight: float = 0.25,
    member: Any = None,
) -> pd.DataFrame:
    """N1 (industry+size neutral) vs N2 (size neutral + industry-strength tilt, 0.25 weight), member-only."""
    frame = values if isinstance(values, pd.DataFrame) else pd.DataFrame(values)
    frame = frame.astype(np.float64)
    columns = list(frame.columns)
    mask = _as_member(member, frame.index, columns)
    mask_frame = pd.DataFrame(mask, index=frame.index, columns=columns) if mask is not None else None
    if mask_frame is not None:
        frame = frame.where(mask_frame)
    code = str(mode).upper()
    if code == "N1":
        return neutralize_n1(frame, industry, size, member=mask)
    if code == "N2":
        if industry_strength is None:
            raise ValueError("N2 requires an industry_strength panel (e.g. F_IND_MOM).")
        base = cs_z(neutralize_n1(frame, None, size, member=mask), mask)
        strength = industry_strength if isinstance(industry_strength, pd.DataFrame) else pd.DataFrame(industry_strength)
        strength = strength.reindex(index=frame.index, columns=frame.columns).astype(np.float64)
        if mask_frame is not None:
            strength = strength.where(mask_frame)
        tilt = cs_z(strength, mask)
        weight = float(tilt_weight)
        out = (1.0 - weight) * base + weight * tilt
        out = out.where(np.isfinite(base) & np.isfinite(tilt))
        if mask_frame is not None:
            out = out.where(mask_frame)
        return out
    raise ValueError(f"Unsupported neutralization mode: {mode!r}")


# ── C group: point-in-time financial snapshot & marginal fundamentals ───────────────────────────

@dataclass
class _FinSnapshot:
    arrays: dict[str, np.ndarray]
    any_financial: np.ndarray
    st_known: np.ndarray
    st_true: np.ndarray


def _fresh_mask(period_end: np.ndarray, close_times: np.ndarray, staleness_days: float) -> np.ndarray:
    exists = np.isfinite(period_end) & (period_end > 0)
    age = close_times[:, None].astype(np.float64) - period_end
    return exists & (age >= -float(DAY_MS)) & (age <= float(staleness_days) * DAY_MS)


def _financial_snapshot(v: _View, staleness_days: float = FIN_STALENESS_DAYS) -> _FinSnapshot:
    t_len, n_cols = len(v.dates), len(v.columns)
    keys = (
        "np_ttm", "np_ytd", "cfo", "cfo_prev", "eps", "yoyni", "yoyni_prev",
        "roe", "roe_yago", "yoyor", "yoyor_prev", "bps",
    )
    arrays = {key: np.full((t_len, n_cols), np.nan, dtype=np.float64) for key in keys}
    ends = {key: np.full((t_len, n_cols), np.nan, dtype=np.float64)
            for key in ("np_ttm", "np_ytd", "cfo", "eps", "yoyni", "roe", "yoyor", "bps")}
    any_financial = np.zeros((t_len, n_cols), dtype=bool)

    # ST mask from the causal panel.st DataFrame.
    st_known = np.zeros((t_len, n_cols), dtype=bool)
    st_true = np.zeros((t_len, n_cols), dtype=bool)
    if v.st is not None:
        st_df = v.st.reindex(index=v.dates, columns=v.columns)
        st_known = st_df.notna().to_numpy(dtype=bool)
        st_true = st_df.fillna(False).to_numpy(dtype=bool)

    for j, col in enumerate(v.columns):
        raw_rows = v.financials.get(col) or []
        parsed: list[tuple[int, int, str, str, float]] = []
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            metric = _short_metric(row.get("metric"))
            if metric not in _CN_ST_METRICS:
                continue
            known_i = _to_ms(row.get("knownAt"))
            end_i = _to_ms(row.get("periodEnd"))
            value = row.get("value")
            try:
                val = float(value)
            except (TypeError, ValueError):
                continue
            if known_i is None or end_i is None or not np.isfinite(val):
                continue
            parsed.append((known_i, end_i, str(row.get("periodKind") or ""), metric, val))
        if not parsed:
            continue
        parsed.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
        records: dict[str, dict[tuple[int, str], float]] = {}
        event_times: list[int] = []
        event_values: dict[str, list[float]] = {key: [] for key in (*keys, "np_ttm_end", "np_ytd_end", "cfo_end",
                                                                       "eps_end", "yoyni_end", "roe_end", "yoyor_end",
                                                                       "bps_end")}
        event_any: list[bool] = []
        idx = 0
        while idx < len(parsed):
            known_i = parsed[idx][0]
            while idx < len(parsed) and parsed[idx][0] == known_i:
                _k, end_i, kind, metric, val = parsed[idx]
                records.setdefault(metric, {})[(end_i, kind)] = val
                idx += 1

            def latest(metric: str):
                items = records.get(metric) or {}
                if not items:
                    return None
                (end_i, kind), val = max(items.items(), key=lambda item: (item[0][0], item[0][1]))
                return end_i, kind, val

            def previous(metric: str, current_end: int):
                items = records.get(metric) or {}
                candidates = [(end_i, kind, val) for (end_i, kind), val in items.items() if end_i < current_end]
                if not candidates:
                    return None
                return max(candidates, key=lambda item: (item[0], item[1]))

            def year_ago(metric: str, current_end: int, current_kind: str):
                items = records.get(metric) or {}
                candidates = []
                for (end_i, kind), val in items.items():
                    if current_kind and kind and kind != current_kind:
                        continue
                    gap = current_end - end_i
                    if 330 * DAY_MS <= gap <= 400 * DAY_MS:
                        candidates.append((abs(gap - int(365.25 * DAY_MS)), end_i, kind, val))
                if not candidates:
                    return None
                _dist, end_i, kind, val = min(candidates, key=lambda item: (item[0], item[1], item[2]))
                return end_i, kind, val

            vals: dict[str, float] = {key: np.nan for key in keys}
            end_vals: dict[str, float] = {key: np.nan for key in
                                          ("np_ttm", "np_ytd", "cfo", "eps", "yoyni", "roe", "yoyor", "bps")}

            np_ttm = latest("PARENT_NETPROFIT_TTM")
            if np_ttm is not None:
                vals["np_ttm"], end_vals["np_ttm"] = np_ttm[2], np_ttm[0]
            np_ytd = latest("PARENT_NETPROFIT")
            if np_ytd is not None:
                vals["np_ytd"], end_vals["np_ytd"] = np_ytd[2], np_ytd[0]
            cfo = latest("MGJYXJJE_TTM")
            if cfo is not None:
                vals["cfo"], end_vals["cfo"] = cfo[2], cfo[0]
                prev = previous("MGJYXJJE_TTM", cfo[0])
                if prev is not None:
                    vals["cfo_prev"] = prev[2]
            eps = latest("BASIC_EPS_TTM")
            if eps is not None:
                vals["eps"], end_vals["eps"] = eps[2], eps[0]
            yoyni = latest("YOYNI")
            if yoyni is not None:
                vals["yoyni"], end_vals["yoyni"] = yoyni[2], yoyni[0]
                prev = previous("YOYNI", yoyni[0])
                if prev is not None:
                    vals["yoyni_prev"] = prev[2]
            roe = latest("WEIGHTAVG_ROE_TTM")
            if roe is not None:
                vals["roe"], end_vals["roe"] = roe[2], roe[0]
                prior = year_ago("WEIGHTAVG_ROE_TTM", roe[0], roe[1])
                if prior is not None:
                    vals["roe_yago"] = prior[2]
            yoyor = latest("YOYOR")
            if yoyor is not None:
                vals["yoyor"], end_vals["yoyor"] = yoyor[2], yoyor[0]
                prev = previous("YOYOR", yoyor[0])
                if prev is not None:
                    vals["yoyor_prev"] = prev[2]
            bps = latest("BPS")
            if bps is not None:
                vals["bps"], end_vals["bps"] = bps[2], bps[0]

            event_times.append(known_i)
            for key in keys:
                event_values[key].append(vals[key])
            for key in ("np_ttm", "np_ytd", "cfo", "eps", "yoyni", "roe", "yoyor", "bps"):
                event_values[f"{key}_end"].append(end_vals[key])
            event_any.append(bool(records))

        times_arr = np.asarray(event_times, dtype=np.int64)
        pos = np.searchsorted(times_arr, v.close_times, side="right") - 1
        valid = pos >= 0
        if not valid.any():
            continue
        any_financial[valid, j] = np.asarray(event_any, dtype=bool)[pos[valid]]
        for key in keys:
            values = np.asarray(event_values[key], dtype=np.float64)
            arrays[key][valid, j] = values[pos[valid]]
        for key in ("np_ttm", "np_ytd", "cfo", "eps", "yoyni", "roe", "yoyor", "bps"):
            ends[key][valid, j] = np.asarray(event_values[f"{key}_end"], dtype=np.float64)[pos[valid]]

    # Freshness gating (270 calendar days behind the observation close) for every primary report.
    fresh = {key: _fresh_mask(ends[key], v.close_times, staleness_days)
             for key in ("np_ttm", "np_ytd", "cfo", "eps", "yoyni", "roe", "yoyor", "bps")}
    arrays["fresh"] = fresh  # type: ignore[assignment]
    return _FinSnapshot(arrays=arrays, any_financial=any_financial, st_known=st_known, st_true=st_true)


def _fin_arrays(data: Any, *, staleness_days: float = FIN_STALENESS_DAYS) -> tuple[_View, _FinSnapshot]:
    v = _view(data)
    return v, _financial_snapshot(v, staleness_days)


def f_np_accel(data: Any, *, _v: _View | None = None, _fin: _FinSnapshot | None = None) -> pd.DataFrame:
    """F_NP_ACCEL = YOYNI(t) - YOYNI(prev_qtr), latest report <=270 days old."""
    v, fin = (_v, _fin) if _v is not None and _fin is not None else _fin_arrays(data)
    a = fin.arrays
    fresh = a["fresh"]["yoyni"]
    with np.errstate(invalid="ignore"):
        out = np.where(fresh & np.isfinite(a["yoyni"]) & np.isfinite(a["yoyni_prev"]),
                       a["yoyni"] - a["yoyni_prev"], np.nan)
    return _mask_member(_frame(out, v), v)


def f_roe_delta(data: Any, *, _v: _View | None = None, _fin: _FinSnapshot | None = None) -> pd.DataFrame:
    """F_ROE_DELTA = WEIGHTAVG_ROE_TTM(t) - WEIGHTAVG_ROE_TTM(t - 4 qtr)."""
    v, fin = (_v, _fin) if _v is not None and _fin is not None else _fin_arrays(data)
    a = fin.arrays
    fresh = a["fresh"]["roe"]
    with np.errstate(invalid="ignore"):
        out = np.where(fresh & np.isfinite(a["roe"]) & np.isfinite(a["roe_yago"]),
                       a["roe"] - a["roe_yago"], np.nan)
    return _mask_member(_frame(out, v), v)


def f_rev_cfo(data: Any, *, _v: _View | None = None, _fin: _FinSnapshot | None = None) -> pd.DataFrame:
    """F_REV_CFO = 0.5*z(YOYOR(t)-YOYOR(prev_qtr)) + 0.5*z((MGJYXJJE_TTM-BASIC_EPS_TTM)/max(|BPS|,1))."""
    v, fin = (_v, _fin) if _v is not None and _fin is not None else _fin_arrays(data)
    a = fin.arrays
    fresh_yoyor = a["fresh"]["yoyor"]
    with np.errstate(invalid="ignore"):
        rev_accel = np.where(fresh_yoyor & np.isfinite(a["yoyor"]) & np.isfinite(a["yoyor_prev"]),
                             a["yoyor"] - a["yoyor_prev"], np.nan)
    fresh_cash = a["fresh"]["cfo"] & a["fresh"]["eps"] & a["fresh"]["bps"]
    with np.errstate(invalid="ignore", divide="ignore"):
        quality = np.where(fresh_cash & np.isfinite(a["cfo"]) & np.isfinite(a["eps"]) & np.isfinite(a["bps"]),
                           (a["cfo"] - a["eps"]) / np.maximum(np.abs(a["bps"]), 1.0), np.nan)
    z_rev = cs_z(_frame(rev_accel, v), v.member)
    z_cash = cs_z(_frame(quality, v), v.member)
    out = 0.5 * z_rev + 0.5 * z_cash
    return _mask_member(out.where(np.isfinite(z_rev) & np.isfinite(z_cash)), v)


def compute_hard_filter(data: Any, *, staleness_days: float = FIN_STALENESS_DAYS,
                        _v: _View | None = None, _fin: _FinSnapshot | None = None) -> dict[str, Any]:
    """Pre-trade hard exclusion mask (True = excluded) plus per-reason masks and coverage diagnostics.

    Rules (only triggered when a point-in-time valid record exists and is fresh <=270 days):
      1. cn-st known ST on the session day;
      2. consecutive loss: PARENT_NETPROFIT_TTM < 0 and latest PARENT_NETPROFIT < 0;
      3. cash-flow deterioration: PARENT_NETPROFIT_TTM > 0 and
         (MGJYXJJE_TTM < 0 for two consecutive reports, or MGJYXJJE_TTM < -0.5 * |BASIC_EPS_TTM|).
    Missing records are never silently treated as clean; coverage counts expose them.
    """
    v, fin = (_v, _fin) if _v is not None and _fin is not None else _fin_arrays(data, staleness_days=staleness_days)
    a = fin.arrays
    fresh = a["fresh"]

    st_hit = fin.st_true & fin.st_known
    with np.errstate(invalid="ignore"):
        loss_hit = (fresh["np_ttm"] & fresh["np_ytd"] & np.isfinite(a["np_ttm"]) & np.isfinite(a["np_ytd"])
                    & (a["np_ttm"] < 0.0) & (a["np_ytd"] < 0.0))
        cfo_fresh = fresh["cfo"] & np.isfinite(a["cfo"])
        two_periods = cfo_fresh & np.isfinite(a["cfo_prev"]) & (a["cfo"] < 0.0) & (a["cfo_prev"] < 0.0)
        eps_fresh = fresh["eps"] & np.isfinite(a["eps"])
        per_share = cfo_fresh & eps_fresh & (a["cfo"] < -0.5 * np.abs(a["eps"]))
        cfo_hit = (fresh["np_ttm"] & np.isfinite(a["np_ttm"]) & (a["np_ttm"] > 0.0)
                   & (two_periods | per_share))
    exclude = st_hit | loss_hit | cfo_hit
    total_cells = int(exclude.size)
    st_known = fin.st_known
    fin_known = fin.any_financial
    coverage = {
        "totalCells": total_cells,
        "stKnownCells": int(st_known.sum()),
        "financialKnownCells": int(fin_known.sum()),
        "missingBothCells": int((~st_known & ~fin_known).sum()),
        "stMissingCells": int((~st_known).sum()),
        "financialMissingCells": int((~fin_known).sum()),
        "excludedCells": int(exclude.sum()),
    }
    return {
        "exclude": exclude,
        "keep": ~exclude,
        "reasons": {"st": st_hit, "consecutiveLoss": loss_hit, "cashFlowDeterioration": cfo_hit},
        "coverage": coverage,
        "dates": v.dates,
        "columns": v.columns,
    }


def compute_factor_bundle(
    data: Any,
    *,
    staleness_days: float = FIN_STALENESS_DAYS,
    factor_names: tuple[str, ...] | None = None,
    include_hard_filter: bool = True,
) -> dict[str, Any]:
    """Compute pre-registered factors (optionally a subset) and the hard filter from one snapshot."""
    v = _view(data)
    fin = _financial_snapshot(v, staleness_days=staleness_days) if (
        include_hard_filter or factor_names is None or any(n in {"F_NP_ACCEL", "F_ROE_DELTA", "F_REV_CFO"} for n in factor_names)
    ) else None
    builders = {
        "F_OVN_INTRA": lambda: f_ovn_intra(data, _view_obj=v),
        "F_IVOL": lambda: f_ivol(data, _view_obj=v),
        "F_VP_CORR": lambda: f_vp_corr(data, _view_obj=v),
        "F_HIGH52": lambda: f_high52(data, _view_obj=v),
        "F_ABNORM_TURN": lambda: f_abnorm_turn(data, _view_obj=v),
        "F_SKEW": lambda: f_skew(data, _view_obj=v),
        "F_IND_MOM": lambda: f_ind_mom(data, _view_obj=v),
        "F_NP_ACCEL": lambda: f_np_accel(data, _v=v, _fin=fin),
        "F_ROE_DELTA": lambda: f_roe_delta(data, _v=v, _fin=fin),
        "F_REV_CFO": lambda: f_rev_cfo(data, _v=v, _fin=fin),
    }
    selected = FACTOR_NAMES if factor_names is None else tuple(factor_names)
    factors = {name: builders[name]() for name in selected}
    hard = compute_hard_filter(data, staleness_days=staleness_days, _v=v, _fin=fin) if include_hard_filter else None
    return {"factors": factors, "hardFilter": hard}


def compute_all_factors(data: Any) -> dict[str, pd.DataFrame]:
    """Return all 10 pre-registered factor panels as ``{name: DataFrame}``."""
    return compute_factor_bundle(data)["factors"]


# ── G07 anti-lookahead perturbation verification ───────────────────────────────────────────────

def _bit_equal(a: np.ndarray, b: np.ndarray) -> tuple[bool, int]:
    a = np.asarray(a, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64)
    if a.shape != b.shape:
        return False, int(max(a.size, b.size))
    both_nan = np.isnan(a) & np.isnan(b)
    same = ((a == b) & (np.signbit(a) == np.signbit(b))) | both_nan
    return bool(same.all()), int((~same).sum())


def _perturb_panel_after(panel: Any, cutoff_index: int, *, seed: int = 20261223) -> Any:
    """Return a shallow-copied panel with only mutable, perturbed state duplicated.

    ``copy.deepcopy(panel)`` over a 4,500-column ``panel_all`` duplicates every
    array, the instrument metadata and cached frames (multi-GB RSS spike).  A
    shallow copy plus per-array copies of just the fields we overwrite keeps the
    memory bound to the preserved output while keeping the source panel intact.
    """
    rng = np.random.default_rng(seed)
    perturbed = copy.copy(panel)
    t_len = len(panel.labels)
    cut = cutoff_index + 1
    if cut >= t_len:
        perturbed._derived = {}
        perturbed._cache = {}
        return perturbed
    # Copy only the mutable containers/arrays we overwrite after the cutoff.
    source_fields = getattr(panel, "fields", None)
    if isinstance(source_fields, dict):
        fields = dict(source_fields)
        for key in (
            "open", "high", "low", "close", "raw_open", "raw_high", "raw_low", "raw_close",
            "volume", "raw_volume", "turnover", "mp", "mv",
        ):
            if key in fields:
                arr = np.array(fields[key], dtype=np.float64, copy=True)
                fields[key] = arr
        perturbed.fields = fields
    # OHLCV / turnover / raw fields after the cutoff.
    for key in ("open", "high", "low", "close", "raw_open", "raw_high", "raw_low", "raw_close"):
        if isinstance(perturbed.fields, dict) and key in perturbed.fields:
            shape = perturbed.fields[key][cut:].shape
            mult = rng.uniform(0.5, 3.5, size=shape)
            perturbed.fields[key][cut:] = perturbed.fields[key][cut:] * mult + rng.uniform(-2.0, 5.0, size=shape)
    for key in ("volume", "raw_volume", "turnover"):
        if isinstance(perturbed.fields, dict) and key in perturbed.fields:
            shape = perturbed.fields[key][cut:].shape
            perturbed.fields[key][cut:] = perturbed.fields[key][cut:] * rng.uniform(0.2, 5.0, size=shape)
    # Adjustment multipliers after the cutoff (corporate-action regime changes).
    for key in ("mp", "mv"):
        if isinstance(perturbed.fields, dict) and key in perturbed.fields:
            shape = perturbed.fields[key][cut:].shape
            perturbed.fields[key][cut:] = perturbed.fields[key][cut:] * rng.uniform(0.5, 2.0, size=shape)
    # Corporate actions whose exDate/knownAt is after the cutoff close.
    cutoff_ms = int(panel.close_times[cutoff_index])
    source_actions = getattr(panel, "corporate_actions", None)
    if source_actions:
        new_actions: dict[str, list[dict[str, Any]]] = {}
        for iid, events in source_actions.items():
            mutated = []
            for event in events or []:
                row = dict(event)
                ex = row.get("exDate")
                known = row.get("knownAt")
                ex_ms = int(ex) if isinstance(ex, (int, np.integer)) else None
                known_ms = int(known) if isinstance(known, (int, np.integer)) else None
                if (ex_ms is not None and ex_ms > cutoff_ms) or (known_ms is not None and known_ms > cutoff_ms):
                    row["ratio"] = float(rng.uniform(0.1, 5.0))
                    row["cashDividend"] = float(rng.uniform(0.0, 10.0))
                    row["knownAt"] = max(int(known_ms or cutoff_ms) + 86_400_000, cutoff_ms + 86_400_000)
                mutated.append(row)
            new_actions[iid] = mutated
        perturbed.corporate_actions = new_actions
    elif hasattr(panel, "corporate_actions"):
        perturbed.corporate_actions = {}
    # Financial rows published after the cutoff close: randomise value/period and push knownAt later.
    source_fin = getattr(panel, "financials", None)
    if source_fin is not None:
        mutated_fin: dict[str, list[dict[str, Any]]] = {}
        for col, rows in source_fin.items():
            out_rows = []
            for row in rows or []:
                item = dict(row)
                known = _to_ms(item.get("knownAt")) or 0
                if known > cutoff_ms:
                    item["value"] = float(rng.normal(0.0, 10.0)) * max(1.0, abs(float(item.get("value") or 0.0)))
                    end = _to_ms(item.get("periodEnd")) or cutoff_ms
                    item["periodEnd"] = end + int(rng.integers(1, 400)) * DAY_MS
                    item["knownAt"] = known + int(rng.integers(1, 400)) * DAY_MS
                out_rows.append(item)
            # Add a fake future announcement row as well.
            out_rows.append({
                "metric": "em:YOYNI", "periodEnd": cutoff_ms + 30 * DAY_MS, "periodKind": "Q1",
                "value": float(rng.normal(0.0, 100.0)), "knownAt": cutoff_ms + 45 * DAY_MS,
            })
            mutated_fin[col] = out_rows
        perturbed.financials = mutated_fin
    # ST grid rows after the cutoff: randomise booleans / NA.
    source_st = getattr(panel, "st", None)
    if isinstance(source_st, pd.DataFrame):
        st = source_st.copy()
        if cut < t_len:
            block = pd.DataFrame(
                rng.integers(0, 2, size=(t_len - cut, st.shape[1]), dtype=np.int64).astype(bool),
                index=st.index[cut:], columns=st.columns,
            )
            st.iloc[cut:] = block
        perturbed.st = st.astype("boolean")
    # Industry labels after the cutoff (should never influence earlier cross-sections).
    source_ind = getattr(panel, "industry", None)
    if source_ind is not None and isinstance(source_ind, pd.DataFrame):
        ind = source_ind.copy()
        if cut < t_len:
            codes = rng.integers(0, 5, size=(t_len - cut, ind.shape[1]), dtype=np.int64)
            block = pd.DataFrame(
                np.vectorize(lambda x: f"PERTURB_{x}")(codes),
                index=ind.index[cut:], columns=ind.columns,
            )
            ind.iloc[cut:] = block
        perturbed.industry = ind
    perturbed._derived = {}
    perturbed._cache = {}
    return perturbed


def g07_perturbation_check(
    data: Any,
    cutoff_index: int | None = None,
    *,
    cutoff_date: str | None = None,
    seed: int = 20261223,
    staleness_days: float = FIN_STALENESS_DAYS,
    factor_names: tuple[str, ...] | None = None,
    include_hard_filter: bool = True,
) -> dict[str, Any]:
    """Perturb OHLCV/actions/financials/st after T and verify all factor values & hard filter up to T are bit-exact."""
    panel = getattr(data, "_panel", data)
    t_len = len(panel.labels)
    if cutoff_index is None:
        if cutoff_date is None:
            raise ValueError("Provide cutoff_index or cutoff_date.")
        labels = pd.to_datetime(np.asarray(panel.dates)).strftime("%Y-%m-%d")
        candidates = [i for i, day in enumerate(labels) if day <= str(cutoff_date)[:10]]
        if not candidates:
            raise ValueError(f"No bar at or before cutoff_date {cutoff_date!r}.")
        cutoff_index = candidates[-1]
    cutoff_index = max(0, min(int(cutoff_index), t_len - 1))
    perturbed = _perturb_panel_after(panel, cutoff_index, seed=seed)

    original_bundle = compute_factor_bundle(
        panel, staleness_days=staleness_days, factor_names=factor_names, include_hard_filter=include_hard_filter,
    )
    perturbed_bundle = compute_factor_bundle(
        perturbed, staleness_days=staleness_days, factor_names=factor_names, include_hard_filter=include_hard_filter,
    )
    prefix = slice(0, cutoff_index + 1)
    factor_report: dict[str, dict[str, Any]] = {}
    all_exact = True
    for name in (FACTOR_NAMES if factor_names is None else tuple(factor_names)):
        a = original_bundle["factors"][name].to_numpy(dtype=np.float64)[prefix]
        b = perturbed_bundle["factors"][name].to_numpy(dtype=np.float64)[prefix]
        exact, mismatches = _bit_equal(a, b)
        finite_diff = np.where(np.isfinite(a) & np.isfinite(b), np.abs(a - b), 0.0)
        factor_report[name] = {
            "exact": exact,
            "mismatches": mismatches,
            "maxAbsDiff": float(np.max(finite_diff)) if finite_diff.size else 0.0,
        }
        all_exact &= exact

    hard_a = original_bundle["hardFilter"]
    hard_b = perturbed_bundle["hardFilter"]
    if hard_a is None or hard_b is None:
        hard_exact = True
        hard_report = {"exact": True, "skipped": True, "excludeMismatches": 0, "reasonsExact": True}
    else:
        exclude_a = np.asarray(hard_a["exclude"], dtype=bool)[prefix]
        exclude_b = np.asarray(hard_b["exclude"], dtype=bool)[prefix]
        hard_mismatches = int(np.sum(exclude_a != exclude_b))
        reasons_exact = all(
            _bit_equal(np.asarray(hard_a["reasons"][key], dtype=np.float64)[prefix],
                       np.asarray(hard_b["reasons"][key], dtype=np.float64)[prefix])[0]
            for key in hard_a["reasons"]
        )
        hard_exact = hard_mismatches == 0 and reasons_exact
        hard_report = {"exact": hard_exact, "excludeMismatches": hard_mismatches, "reasonsExact": reasons_exact}
    return {
        "passed": bool(all_exact and hard_exact),
        "cutoffIndex": int(cutoff_index),
        "cutoffDate": str(pd.Timestamp(panel.dates[cutoff_index]).date()),
        "cutoffCloseMs": int(panel.close_times[cutoff_index]),
        "factors": factor_report,
        "hardFilter": hard_report,
        "perturbation": {
            "rowsAfterCutoff": int(max(0, t_len - cutoff_index - 1)),
            "seed": int(seed),
            "scope": "OHLCV+turnover+mp/mv+corporate_actions+financials+st+industry after cutoff close",
        },
    }
