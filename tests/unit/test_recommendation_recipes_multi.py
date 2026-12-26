"""Unit tests for the 5 registered daily watch recipes, new factor operators (mean_turnover,
momentum_skip, lowvol_lowturn_composite), float/split-adjusted PIT shares, G07/G08 gates, and DeskStore isolation.
"""
from __future__ import annotations

import copy
import dataclasses
import math
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from modules.recommendation.backend.desk import ensure_watch_binding
from modules.recommendation.backend.desk_store import DeskStore, watch_config
from modules.recommendation.backend.domain import (
    AdapterKind,
    BindingConfig,
    Channel,
    CoverageClass,
    DomainError,
    Mode,
    Outcome,
    ReasonCode,
    content_digest,
)
from modules.recommendation.backend.recipes import (
    CSI300_LOW_TURNOVER_V1,
    CSI300_LOWVOL_V1,
    CSI300_MOMENTUM_12_1_V1,
    CSI500_HIGH_250_V1,
    CSI500_LOW_SKEW_V1,
    CSI500_LOWVOL_LOWTURN_V1,
    LOWVOL_DAILY_V1,
    RECIPES,
    DailyWatchRecipe,
    build_custom_recipe,
    get_recipe,
    template_catalog,
)
from modules.recommendation.backend.watch import render_watch_markdown, run_watch_day
from modules.recommendation.backend.watch_engine import (
    WatchInputBundle,
    _mad_clip_1d,
    _neutralize_1d,
    _zscore_1d,
    compute_daily_watch,
    evaluate_watch_readiness,
    resolve_shares_pit,
)

LOCKED_LOWVOL_DAILY_V1_DIGEST = "e239d8b341e3b66cd0c725f581015e75b3dc81919babfdcec6d1aa677f0f91b3"
WS = "ws-multi-recipes"


def _trading_days(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _synthetic_multi_bundle(
    days: list[str],
    day_idx: int,
    *,
    n_stocks: int = 24,
    seed: int = 101,
    include_float_shares: bool = True,
    split_stock_idx: int | None = None,
    split_day_offset: int = -5,
    split_ratio: float = 1.5,
) -> WatchInputBundle:
    rng = np.random.default_rng(seed)
    day_iso = days[day_idx]
    cutoff = f"{day_iso}T15:00:00+08:00"
    cal_sessions = tuple({"date": d, "close": f"{d}T15:00:00+08:00"} for d in days[: day_idx + 1])
    industries = ["金融", "制造", "科技", "消费"]

    members = []
    instruments = {}
    bars = {}
    factors = {}
    classifications = {}
    shares = {}

    split_day_idx = (day_idx + split_day_offset) if split_stock_idx is not None else None
    split_day_iso = days[split_day_idx] if split_day_idx is not None else None

    for i in range(n_stocks):
        iid = f"vi2_multi_{i:04d}"
        sym = f"{600000 + i:06d}.SH"
        members.append({
            "instrumentId": iid,
            "code": sym,
            "symbol": sym,
            "name": f"测试股{i:02d}",
            "start": days[0],
            "end": None,
            "knownAt": f"{days[0]}T00:00:00+08:00",
        })
        instruments[iid] = {
            "instrumentId": iid,
            "symbol": sym,
            "displaySymbol": sym,
            "name": f"测试股{i:02d}",
            "assetClass": "equity",
            "listedFrom": "2018-01-02",
            "adjustmentEligible": True,
        }

        drift = 0.0003 * ((i % 7) - 3)
        sigma = 0.010 + 0.0012 * (i % 10)
        rets = rng.normal(drift, sigma, size=day_idx + 1)
        prices = 20.0 * np.cumprod(1.0 + rets)
        base_vol = 2_000_000.0 * (1.0 + 0.35 * (i % 8))
        vols = base_vol * rng.uniform(0.75, 1.25, size=day_idx + 1)

        fac_rows = []
        if split_stock_idx is not None and i == split_stock_idx and split_day_idx is not None and split_day_iso is not None:
            # Post-split raw price drops by 1/split_ratio and raw volume rises by split_ratio
            prices[split_day_idx:] = prices[split_day_idx:] / split_ratio
            vols[split_day_idx:] = vols[split_day_idx:] * split_ratio
            fac_rows.append({
                "exDate": split_day_iso,
                "splitFactor": split_ratio,
                "dividendFactor": 1.0,
                "knownAt": f"{split_day_iso}T00:00:00+08:00",
            })

        bars[iid] = {
            "dates": list(days[: day_idx + 1]),
            "close": [float(round(p, 4)) for p in prices],
            "volume": [float(round(v, 1)) for v in vols],
            "gaps": [],
            "revision": 1,
            "lastBarDate": day_iso,
        }
        factors[iid] = {
            "rows": fac_rows,
            "revision": 1,
            "source": "baostock",
            "start": days[0],
            "end": day_iso,
            "total": len(fac_rows),
            "metaPresent": True,
            "problem": None,
        }
        classifications[iid] = {
            "rows": [{
                "level": "industry",
                "name": industries[i % len(industries)],
                "start": days[0],
                "end": None,
                "knownAt": f"{days[0]}T00:00:00+08:00",
            }],
            "revision": 1,
            "metaPresent": True,
            "problem": None,
        }

        out_sh = float((2 + (i % 6)) * 100_000_000)
        flt_sh = out_sh * (0.35 + 0.10 * (i % 5))
        rep_date = days[max(0, day_idx - 40)]
        known_date = days[max(0, day_idx - 30)]
        sh_rows = [{
            "date": rep_date,
            "shares": out_sh,
            "kind": "outstanding",
            "knownAt": f"{known_date}T15:00:00+08:00",
        }]
        if include_float_shares:
            sh_rows.append({
                "date": rep_date,
                "shares": flt_sh,
                "kind": "float",
                "knownAt": f"{known_date}T15:00:00+08:00",
            })
        shares[iid] = {"rows": sh_rows, "revision": 1, "metaPresent": True, "problem": None}

    return WatchInputBundle(
        session_date=date.fromisoformat(day_iso),
        data_cutoff_at=cutoff,
        calendar_id="XSHG",
        calendar_evidence="verified",
        calendar_covered_until=days[-1],
        calendar_sessions=cal_sessions,
        members_meta={
            "revision": 1,
            "total": n_stocks,
            "received": n_stocks,
            "metaPresent": True,
            "unmapped": 0,
        },
        members=tuple(members),
        instruments=instruments,
        bars=bars,
        factors=factors,
        classifications=classifications,
        shares=shares,
        data_through=day_iso,
    )


def _synth_recipe(base: DailyWatchRecipe, *, n_stocks: int = 24, top_n: int = 5) -> DailyWatchRecipe:
    return dataclasses.replace(
        base,
        recipe_id=f"test-{base.recipe_id}",
        expected_constituent_count=n_stocks,
        top_n=top_n,
    )


def test_lowvol_daily_v1_digest_locked_and_registered_recipes():
    # Hard backward-compatibility contract: existing #8 digest must NEVER drift
    assert LOWVOL_DAILY_V1.digest() == LOCKED_LOWVOL_DAILY_V1_DIGEST
    lowvol_factor_spec = LOWVOL_DAILY_V1.specification()["factor"]
    for forbidden_key in ("skipBars", "turnoverWindow", "turnoverMinPeriods", "turnoverLog", "sharesKind", "splitAdjustShares"):
        assert forbidden_key not in lowvol_factor_spec

    # Registered (2026-12-20 de-duplication requested by the owner): three stylistically distinct bases —
    # #8 CSI 500 low volatility, S3 CSI 300 low turnover, S7 CSI 500 52-week high. S1 csi300-lowvol-v1 (same formula
    # as #8, dominated by S3 in the same pool) and S9 csi500-low-skew-v1 (0.87 daily-return correlation with #8) were
    # taken out of the registry; their constants/operators stay for research but are no longer builder templates.
    expected_ids = {
        "lowvol-daily-v1",
        "csi300-low-turnover-v1",
        "csi500-high-250-v1",
        "csi800-minv-daily-v1",
    }
    assert set(RECIPES.keys()) == expected_ids
    all_specs = (
        LOWVOL_DAILY_V1,
        CSI500_LOWVOL_LOWTURN_V1,
        CSI300_LOWVOL_V1,
        CSI300_LOW_TURNOVER_V1,
        CSI300_MOMENTUM_12_1_V1,
        CSI500_HIGH_250_V1,
        CSI500_LOW_SKEW_V1,
    )
    assert len({r.digest() for r in all_specs}) == 7
    assert len({r.digest() for r in RECIPES.values()}) == len(expected_ids)
    # Defined but not registered: the failed momentum style and the two de-registered defensive duplicates.
    for unregistered in ("csi300-momentum-12-1-v1", "csi300-lowvol-v1", "csi500-low-skew-v1"):
        assert unregistered not in RECIPES
        with pytest.raises(DomainError) as exc:
            get_recipe(unregistered)
        assert exc.value.code == "unknown_recipe"
    assert {r["templateId"] for r in template_catalog()} == expected_ids

    # Verify constituent counts, universes, TopN, directions, and factor kinds
    assert get_recipe("lowvol-daily-v1").expected_constituent_count == 500
    assert CSI500_LOWVOL_LOWTURN_V1.expected_constituent_count == 500
    assert CSI500_LOWVOL_LOWTURN_V1.top_n == 20 and CSI500_LOWVOL_LOWTURN_V1.rank_direction == "desc"
    assert CSI500_LOWVOL_LOWTURN_V1.shares_kind == "outstanding" and CSI500_LOWVOL_LOWTURN_V1.split_adjust_shares is True

    assert CSI300_LOWVOL_V1.index_symbol == "000300.SH" and CSI300_LOWVOL_V1.expected_constituent_count == 300
    assert CSI300_LOWVOL_V1.top_n == 15 and CSI300_LOWVOL_V1.rank_direction == "asc"

    assert CSI300_LOW_TURNOVER_V1.index_symbol == "000300.SH" and CSI300_LOW_TURNOVER_V1.expected_constituent_count == 300
    assert CSI300_LOW_TURNOVER_V1.top_n == 15 and CSI300_LOW_TURNOVER_V1.rank_direction == "asc"
    assert CSI300_LOW_TURNOVER_V1.shares_kind == "float" and CSI300_LOW_TURNOVER_V1.turnover_log is True
    assert CSI300_LOW_TURNOVER_V1.split_adjust_shares is True and CSI300_LOW_TURNOVER_V1.turnover_min_periods == 10

    assert CSI300_MOMENTUM_12_1_V1.index_symbol == "000300.SH" and CSI300_MOMENTUM_12_1_V1.expected_constituent_count == 300
    assert CSI300_MOMENTUM_12_1_V1.top_n == 15 and CSI300_MOMENTUM_12_1_V1.rank_direction == "desc"
    assert CSI300_MOMENTUM_12_1_V1.factor_skip_bars == 20 and CSI300_MOMENTUM_12_1_V1.warmup_bars == 250

    assert CSI500_HIGH_250_V1.index_symbol == "000905.SH" and CSI500_HIGH_250_V1.expected_constituent_count == 500
    assert CSI500_HIGH_250_V1.factor_kind == "high_proximity" and CSI500_HIGH_250_V1.lookback_window == 250
    assert CSI500_HIGH_250_V1.top_n == 20 and CSI500_HIGH_250_V1.rank_direction == "desc" and CSI500_HIGH_250_V1.warmup_bars == 250
    assert CSI500_LOW_SKEW_V1.index_symbol == "000905.SH" and CSI500_LOW_SKEW_V1.expected_constituent_count == 500
    assert CSI500_LOW_SKEW_V1.factor_kind == "return_skew" and CSI500_LOW_SKEW_V1.lookback_window == 120
    assert CSI500_LOW_SKEW_V1.top_n == 20 and CSI500_LOW_SKEW_V1.rank_direction == "asc" and CSI500_LOW_SKEW_V1.warmup_bars == 120
    for recipe in (CSI500_HIGH_250_V1, CSI500_LOW_SKEW_V1):
        assert recipe.neutralize == "industry+size" and recipe.adjustment == "split_dividend"
        assert recipe.source_kind == "builtin" and recipe.specification()["factor"]["kind"] == recipe.factor_kind
    with pytest.raises(DomainError):
        dataclasses.replace(CSI500_HIGH_250_V1, factor_kind="max_drawdown")

    # Validation guards on new recipe parameters
    with pytest.raises(DomainError) as exc_skip:
        dataclasses.replace(CSI300_MOMENTUM_12_1_V1, factor_skip_bars=0)
    assert exc_skip.value.code == "invalid_recipe"

    with pytest.raises(DomainError) as exc_sh:
        dataclasses.replace(CSI300_LOW_TURNOVER_V1, shares_kind="unknown_kind")
    assert exc_sh.value.code == "invalid_recipe"

    with pytest.raises(DomainError) as exc_comp:
        dataclasses.replace(CSI500_LOWVOL_LOWTURN_V1, turnover_window=None)
    assert exc_comp.value.code == "invalid_recipe"


def test_resolve_shares_pit_float_and_split_alignment():
    rows = [
        {"date": "2025-03-31", "shares": 100_000_000, "kind": "outstanding", "knownAt": "2025-04-28T15:00:00+08:00"},
        {"date": "2025-03-31", "shares": 40_000_000, "kind": "float", "knownAt": "2025-04-28T15:00:00+08:00"},
        # Q2 report arrives on 2025-08-29 already reflecting the 1.3x split
        {"date": "2025-06-30", "shares": 130_000_000, "kind": "outstanding", "knownAt": "2025-08-29T15:00:00+08:00"},
        {"date": "2025-06-30", "shares": 52_000_000, "kind": "float", "knownAt": "2025-08-29T15:00:00+08:00"},
    ]
    factors = [
        {"exDate": "2025-06-01", "splitFactor": 1.3, "dividendFactor": 1.0, "knownAt": "2025-06-01T00:00:00+08:00"},
        # Future split after June 15 must NEVER leak
        {"exDate": "2025-07-10", "splitFactor": 2.0, "dividendFactor": 1.0, "knownAt": "2025-07-10T00:00:00+08:00"},
    ]
    cutoff_may = int(pd.Timestamp("2025-05-20T15:00:00+08:00").value)
    cutoff_jun = int(pd.Timestamp("2025-06-15T15:00:00+08:00").value)
    cutoff_sep = int(pd.Timestamp("2025-09-05T15:00:00+08:00").value)

    assert resolve_shares_pit(rows, cutoff_ns=cutoff_jun, kind="outstanding") == 100_000_000.0
    assert resolve_shares_pit(rows, cutoff_ns=cutoff_jun, kind="float") == 40_000_000.0

    # Before ex-date: no split applied
    assert resolve_shares_pit(
        rows, cutoff_ns=cutoff_may, kind="float", split_adjust=True,
        session_date_iso="2025-05-20", factor_rows=factors,
    ) == pytest.approx(40_000_000.0)

    # Between ex-date (06-01) and Q2 report (08-29): 1.3x applied, 07-10 future split ignored
    assert resolve_shares_pit(
        rows, cutoff_ns=cutoff_jun, kind="float", split_adjust=True,
        session_date_iso="2025-06-15", factor_rows=factors,
    ) == pytest.approx(52_000_000.0)

    # After Q2 report (report_date 06-30 > 06-01 split): 06-01 split is NOT double-counted; 07-10 split IS applied (2.0x)
    assert resolve_shares_pit(
        rows, cutoff_ns=cutoff_sep, kind="float", split_adjust=True,
        session_date_iso="2025-09-05", factor_rows=factors,
    ) == pytest.approx(104_000_000.0)


def test_new_factor_operators_numerical_accuracy_and_markdown(tmp_path):
    days = _trading_days(date(2025, 1, 2), 290)
    day_idx = 270
    bundle = _synthetic_multi_bundle(days, day_idx, n_stocks=24, seed=202, split_stock_idx=3, split_day_offset=-5, split_ratio=1.5)
    window_dates = days[: day_idx + 1]

    # 1) mean_turnover (Log(Mean(volume/float_shares, 20)), split-adjusted, asc)
    rec_turn = _synth_recipe(CSI300_LOW_TURNOVER_V1, n_stocks=24, top_n=5)
    comp_turn = compute_daily_watch(bundle, rec_turn)
    assert comp_turn.outcome is Outcome.SELECTED and comp_turn.ranked_count == 24 and comp_turn.selected_count == 5
    by_iid_turn = {r["instrumentId"]: r for r in comp_turn.ranking}
    # Stock 3 split 1.5x at day_idx-5; verify its rawValue uses 1.5x split-adjusted float shares on post-split days
    iid3 = "vi2_multi_0003"
    vols3 = np.asarray(bundle.bars[iid3]["volume"][day_idx - 19 : day_idx + 1], dtype=np.float64)
    flt3 = next(r["shares"] for r in bundle.shares[iid3]["rows"] if r["kind"] == "float")
    eff_sh3 = np.array([flt3 * (1.5 if k >= 14 else 1.0) for k in range(20)], dtype=np.float64)
    expected_log_turn3 = math.log(float(np.mean(vols3 / eff_sh3)))
    assert by_iid_turn[iid3]["rawValue"] == pytest.approx(expected_log_turn3, rel=1e-12)
    assert by_iid_turn[iid3]["rawVolatility"] is None
    # Scores sorted ascending for rank_direction="asc"
    turn_scores = [r["score"] for r in comp_turn.ranking]
    assert turn_scores == sorted(turn_scores)

    # 2) momentum_skip (Close(t-20)/Close(t-250) - 1, desc)
    rec_mom = _synth_recipe(CSI300_MOMENTUM_12_1_V1, n_stocks=24, top_n=5)
    comp_mom = compute_daily_watch(bundle, rec_mom)
    assert comp_mom.outcome is Outcome.SELECTED and comp_mom.ranked_count == 24 and comp_mom.selected_count == 5
    by_iid_mom = {r["instrumentId"]: r for r in comp_mom.ranking}
    # Stock 0 (no split): exact ratio close[day_idx-20] / close[day_idx-250] - 1
    iid0 = "vi2_multi_0000"
    c0 = bundle.bars[iid0]["close"]
    assert by_iid_mom[iid0]["rawValue"] == pytest.approx(c0[day_idx - 20] / c0[day_idx - 250] - 1.0, rel=1e-12)
    assert by_iid_mom[iid0]["rawVolatility"] is None
    mom_scores = [r["score"] for r in comp_mom.ranking]
    assert mom_scores == sorted(mom_scores, reverse=True)

    # 3) lowvol_lowturn_composite (0.5*(-Z(MAD3(Std250))) + 0.5*(-Z(MAD3(LogMeanTurn20))) -> MAD3 -> Z -> neutralize, desc)
    rec_comp = _synth_recipe(CSI500_LOWVOL_LOWTURN_V1, n_stocks=24, top_n=5)
    comp_dual = compute_daily_watch(bundle, rec_comp)
    assert comp_dual.outcome is Outcome.SELECTED and comp_dual.ranked_count == 24 and comp_dual.selected_count == 5
    # Independent reference calculation on stock order 0..23
    raw_vols, raw_lturns, inds, lsizes = [], [], [], []
    for i in range(24):
        iid = f"vi2_multi_{i:04d}"
        s_close = pd.Series(bundle.bars[iid]["close"], index=window_dates)
        if i == 3:
            # Backward split adjust pre-split bars by 1/1.5
            s_close = s_close.copy()
            s_close.iloc[: day_idx - 5] = np.round(s_close.iloc[: day_idx - 5] / 1.5, 4)
        ret = s_close / s_close.shift(1) - 1.0
        raw_vols.append(float(ret.rolling(250, min_periods=1).std(ddof=1).iloc[-1]))
        vols_i = np.asarray(bundle.bars[iid]["volume"][day_idx - 19 : day_idx + 1], dtype=np.float64)
        out_i = next(r["shares"] for r in bundle.shares[iid]["rows"] if r["kind"] == "outstanding")
        eff_out_i = np.array([out_i * (1.5 if (i == 3 and k >= 14) else 1.0) for k in range(20)], dtype=np.float64)
        raw_lturns.append(math.log(float(np.mean(vols_i / eff_out_i))))
        inds.append(bundle.classifications[iid]["rows"][0]["name"])
        lsizes.append(math.log(bundle.bars[iid]["close"][-1] * out_i))

    vz = _zscore_1d(_mad_clip_1d(np.asarray(raw_vols), mad_scale=1.4826, k=3.0), ddof=1)
    tz = _zscore_1d(_mad_clip_1d(np.asarray(raw_lturns), mad_scale=1.4826, k=3.0), ddof=1)
    c_raw = 0.5 * (-vz) + 0.5 * (-tz)
    c_scores = _neutralize_1d(_zscore_1d(_mad_clip_1d(c_raw, mad_scale=1.4826, k=3.0), ddof=1), inds, np.asarray(lsizes))
    by_iid_dual = {r["instrumentId"]: r for r in comp_dual.ranking}
    for i in range(24):
        iid = f"vi2_multi_{i:04d}"
        assert by_iid_dual[iid]["score"] == pytest.approx(float(c_scores[i]), abs=1e-10)
        assert by_iid_dual[iid]["rawVolatility"] == pytest.approx(raw_vols[i], abs=1e-10)
        assert by_iid_dual[iid]["rawValue"] == pytest.approx(float(c_raw[i]), abs=1e-10)

    # Verify run_watch_day & render_watch_markdown work cleanly for all 3 new operator types
    store = DeskStore(tmp_path / "ops.sqlite3")
    store.open_desk()
    try:
        for rec in (rec_turn, rec_mom, rec_comp):
            rev = ensure_watch_binding(store, WS, rec)
            bid = watch_config(WS, rec).binding_id
            res = run_watch_day(
                store, workspace_id=WS, binding_id=bid, revision=rev,
                session_date=bundle.session_date, recipe=rec, bundle=bundle,
                mode=Mode.REPLAY, observed_at="2026-12-14T10:00:00Z",
            )
            assert res["published"] is True
            md = render_watch_markdown(res)
            assert rec.recipe_id in md and "原始因子值" in md
    finally:
        store.close()


def test_high_proximity_and_return_skew_operators_numerical_accuracy(tmp_path):
    """2026-12-20 style study operators: Close(t)/Max(Close, 250)-1 (desc) and Skew(ret, 120) (asc)."""
    days = _trading_days(date(2025, 1, 2), 290)
    day_idx = 270
    bundle = _synthetic_multi_bundle(days, day_idx, n_stocks=24, seed=203, split_stock_idx=3, split_day_offset=-5, split_ratio=1.5)
    iid0 = "vi2_multi_0000"
    c0 = bundle.bars[iid0]["close"]  # no corporate action on stock 0 → adjusted close == raw close

    # 1) high_proximity: distance below the 250-session rolling maximum of the adjusted close
    rec_high = _synth_recipe(CSI500_HIGH_250_V1, n_stocks=24, top_n=5)
    comp_high = compute_daily_watch(bundle, rec_high)
    assert comp_high.outcome is Outcome.SELECTED and comp_high.ranked_count == 24 and comp_high.selected_count == 5
    by_iid_high = {r["instrumentId"]: r for r in comp_high.ranking}
    expected_high = c0[day_idx] / max(c0[day_idx - 249 : day_idx + 1]) - 1.0
    assert by_iid_high[iid0]["rawValue"] == pytest.approx(expected_high, rel=1e-12)
    assert by_iid_high[iid0]["rawVolatility"] is None
    assert by_iid_high[iid0]["rawValue"] <= 0.0
    high_scores = [r["score"] for r in comp_high.ranking]
    assert high_scores == sorted(high_scores, reverse=True)  # desc: closest to the high first
    # The split stock must be evaluated on its split-adjusted series: adjust_close_pit anchors at the session date, so
    # bars before the 1.5x split (at day_idx-5) are scaled DOWN to the post-split share basis (× 1/1.5).
    iid3 = "vi2_multi_0003"
    c3_adj = [c * (1.0 / 1.5) for c in bundle.bars[iid3]["close"][: day_idx - 5]] + list(bundle.bars[iid3]["close"][day_idx - 5 :])
    expected_high3 = c3_adj[day_idx] / max(c3_adj[day_idx - 249 : day_idx + 1]) - 1.0
    assert by_iid_high[iid3]["rawValue"] == pytest.approx(expected_high3, rel=1e-9)

    # 2) return_skew: pandas sample skewness of daily returns over 120 sessions
    rec_skew = _synth_recipe(CSI500_LOW_SKEW_V1, n_stocks=24, top_n=5)
    comp_skew = compute_daily_watch(bundle, rec_skew)
    assert comp_skew.outcome is Outcome.SELECTED and comp_skew.ranked_count == 24 and comp_skew.selected_count == 5
    by_iid_skew = {r["instrumentId"]: r for r in comp_skew.ranking}
    s0 = pd.Series(c0, dtype=np.float64)
    # Production evaluates the two-pass sample skewness of the finite returns inside the trailing 120-return window.
    expected_skew = float((s0 / s0.shift(1) - 1.0).iloc[-120:].skew())
    assert by_iid_skew[iid0]["rawValue"] == pytest.approx(expected_skew, rel=1e-12)
    assert by_iid_skew[iid0]["rawVolatility"] is None
    skew_scores = [r["score"] for r in comp_skew.ranking]
    assert skew_scores == sorted(skew_scores)  # asc: lowest skew first

    # Warm-up floors mirror the study: skew needs >= 60 returns (61 bars), proximity needs >= 125 bars in its
    # window; a shorter series yields NaN (excluded upstream by the readiness gate) rather than a guessed value.
    from modules.recommendation.backend.watch_engine import _compute_raw_factor
    short = pd.Series(c0[day_idx - 50 :], index=days[day_idx - 50 : day_idx + 1])  # 51 bars
    assert not math.isfinite(_compute_raw_factor(short, rec_skew))
    assert not math.isfinite(_compute_raw_factor(short, rec_high))

    # Selection reasons are style-specific
    from modules.recommendation.backend.watch_engine import selection_reason_text
    assert "52 周新高" in selection_reason_text(rec_high, 1)
    assert "偏度" in selection_reason_text(rec_skew, 1)

    # run_watch_day + markdown render end to end for both new recipes
    store = DeskStore(tmp_path / "ops-styles.sqlite3")
    store.open_desk()
    try:
        for rec in (rec_high, rec_skew):
            rev = ensure_watch_binding(store, WS, rec)
            bid = watch_config(WS, rec).binding_id
            res = run_watch_day(
                store, workspace_id=WS, binding_id=bid, revision=rev,
                session_date=bundle.session_date, recipe=rec, bundle=bundle,
                mode=Mode.REPLAY, observed_at="2026-12-20T10:00:00Z",
            )
            assert res["published"] is True
            md = render_watch_markdown(res)
            assert rec.strategy_name in md
    finally:
        store.close()


def test_style_study_templates_build_custom_recipes():
    """The two new registered recipes are valid builder templates with window-aware formulas."""
    high = build_custom_recipe("csi500-high-250-v1", recipe_id="custom-high", recipe_version="1.0.0", name="新高60日",
                               overrides={"lookbackWindow": 60, "topN": 10, "indexSymbol": "000300.SH"})
    assert high.factor_kind == "high_proximity" and high.lookback_window == 60 and high.warmup_bars == 60
    assert high.formula == "$close/Max($close, 60)-1" and high.top_n == 10 and high.index_symbol == "000300.SH"
    assert high.expected_constituent_count == 300 and high.rank_direction == "desc"
    # De-registered recipes are not builder templates any more (their constants remain valid recipes for research)
    with pytest.raises(DomainError) as exc_skew:
        build_custom_recipe("csi500-low-skew-v1", recipe_id="custom-skew", recipe_version="1.0.0", name="低偏度60日",
                            overrides={"lookbackWindow": 60, "topN": 8})
    assert exc_skew.value.code == "unknown_recipe"
    assert CSI500_LOW_SKEW_V1.formula == "Skew($close/Ref($close,1)-1, 120)"
    # Templates cannot borrow knobs of other kinds
    with pytest.raises(DomainError):
        build_custom_recipe("csi500-high-250-v1", recipe_id="custom-bad", recipe_version="1.0.0", name="x",
                            overrides={"skipBars": 5})
    with pytest.raises(DomainError):
        build_custom_recipe("csi300-low-turnover-v1", recipe_id="custom-bad2", recipe_version="1.0.0", name="x",
                            overrides={"skipBars": 5})


@pytest.mark.parametrize("lookback", [5, 10, 19])
def test_short_custom_windows_do_not_raise_for_style_study_operators(lookback):
    """Regression (review 2026-12-20): min_periods used to be hard-coded to max(20, window//2) and pandas raised
    ``ValueError: min_periods 20 must be <= window`` for any custom strategy with lookbackWindow 5..19 on the two
    operators registered from the ten-style study."""
    days = _trading_days(date(2025, 1, 2), 290)
    day_idx = 270
    bundle = _synthetic_multi_bundle(days, day_idx, n_stocks=24, seed=204, split_stock_idx=1, split_day_offset=-3, split_ratio=1.2)
    from modules.recommendation.backend.watch_engine import _compute_raw_factor

    # csi500-high-250-v1 is a registered template; csi500-low-skew-v1 was de-registered on 2026-12-20, so its short
    # window is exercised through the constant (same operator path) rather than the builder.
    recs = [
        build_custom_recipe("csi500-high-250-v1", recipe_id=f"custom-high-{lookback}", recipe_version="1.0.0",
                            name=f"新高{lookback}日", overrides={"lookbackWindow": lookback, "topN": 5}),
        dataclasses.replace(CSI500_LOW_SKEW_V1, lookback_window=lookback, warmup_bars=lookback, top_n=5),
    ]
    for rec in recs:
        assert rec.lookback_window == lookback and rec.warmup_bars == lookback
        comp = compute_daily_watch(bundle, _synth_recipe(rec, n_stocks=24, top_n=5))
        assert comp.outcome is Outcome.SELECTED and comp.ranked_count == 24 and comp.selected_count == 5
        scores = [r["score"] for r in comp.ranking]
        assert scores == sorted(scores, reverse=(rec.rank_direction == "desc"))
        # Direct operator call on a window-sized series: finite, and no ValueError for every allowed short window.
        c0 = pd.Series(bundle.bars["vi2_multi_0000"]["close"][-(lookback + 1):], dtype=np.float64,
                       index=days[day_idx - lookback: day_idx + 1])
        assert math.isfinite(_compute_raw_factor(c0, rec))
        # Too few finite observations (a suspension gap inside the window) yields NaN instead of raising or
        # guessing: for lookback < 20 both operators require the full window of valid values.
        gapped = c0.copy()
        gapped.iloc[1:3] = float("nan")
        assert not math.isfinite(_compute_raw_factor(gapped, rec))


@pytest.mark.parametrize(
    "base_recipe",
    [
        CSI500_LOWVOL_LOWTURN_V1,
        CSI300_LOW_TURNOVER_V1,
        CSI300_MOMENTUM_12_1_V1,
        CSI500_HIGH_250_V1,
        CSI500_LOW_SKEW_V1,
    ],
)
def test_g07_zero_lookahead_perturbation_all_new_operators(tmp_path, base_recipe):
    days = _trading_days(date(2025, 1, 2), 290)
    day_idx = 270
    next_day = days[day_idx + 1]
    base_bundle = _synthetic_multi_bundle(days, day_idx, n_stocks=24, seed=303, split_stock_idx=2)
    rec = _synth_recipe(base_recipe, n_stocks=24, top_n=5)

    # Perturb future bars, corporate actions, outstanding+float shares, and classifications strictly after D
    perturbed = copy.deepcopy(base_bundle)
    for iid in list(perturbed.bars):
        perturbed.bars[iid]["dates"].append(next_day)
        perturbed.bars[iid]["close"].append(9999.0)
        perturbed.bars[iid]["volume"].append(999_999_999.0)
        perturbed.bars[iid]["revision"] += 1
        perturbed.factors[iid]["rows"].append({
            "exDate": next_day,
            "splitFactor": 4.0,
            "dividendFactor": 0.6,
            "knownAt": f"{next_day}T00:00:00+08:00",
        })
        perturbed.factors[iid]["total"] = len(perturbed.factors[iid]["rows"])
        perturbed.factors[iid]["end"] = next_day
        perturbed.factors[iid]["revision"] += 1
        perturbed.shares[iid]["rows"].extend([
            {"date": next_day, "shares": 9.9e12, "kind": "outstanding", "knownAt": f"{next_day}T09:00:00+08:00"},
            {"date": next_day, "shares": 8.8e12, "kind": "float", "knownAt": f"{next_day}T09:00:00+08:00"},
        ])
        perturbed.shares[iid]["revision"] += 1
        perturbed.classifications[iid]["rows"].append({
            "level": "industry",
            "name": "未来行业变更",
            "start": next_day,
            "end": None,
            "knownAt": f"{next_day}T09:00:00+08:00",
        })
        perturbed.classifications[iid]["revision"] += 1

    store = DeskStore(tmp_path / f"g07-{base_recipe.recipe_id}.sqlite3")
    store.open_desk()
    try:
        rev = ensure_watch_binding(store, WS, rec)
        bid = watch_config(WS, rec).binding_id
        r1 = run_watch_day(
            store, workspace_id=WS, binding_id=bid, revision=rev,
            session_date=base_bundle.session_date, recipe=rec, bundle=base_bundle,
            mode=Mode.REPLAY, observed_at="2026-12-14T10:00:00Z",
        )
        r2 = run_watch_day(
            store, workspace_id=WS, binding_id=bid, revision=rev,
            session_date=base_bundle.session_date, recipe=rec, bundle=perturbed,
            mode=Mode.REPLAY, observed_at="2026-12-14T10:05:00Z",
        )
        assert r1["published"] is True and r2["published"] is True
        assert r1["requestKey"] == r2["requestKey"]
        assert r1["resultDigest"] == r2["resultDigest"]
        assert r1["snapshotId"] == r2["snapshotId"] and r2["reused"] is True
        assert r1["payload"]["ranking"] == r2["payload"]["ranking"]
        assert r1["payload"]["targets"] == r2["payload"]["targets"]
    finally:
        store.close()


def test_g08_readiness_blocks_missing_float_shares_and_missing_bars(tmp_path):
    days = _trading_days(date(2025, 1, 2), 120)
    day_idx = 100
    base_bundle = _synthetic_multi_bundle(days, day_idx, n_stocks=24, seed=404, include_float_shares=True)
    rec_flt = _synth_recipe(CSI300_LOW_TURNOVER_V1, n_stocks=24, top_n=5)

    # 1) Missing float shares on 1 stock (outstanding still present!) must block under G08
    b_no_flt = copy.deepcopy(base_bundle)
    b_no_flt.shares["vi2_multi_0000"]["rows"] = [
        r for r in b_no_flt.shares["vi2_multi_0000"]["rows"] if r["kind"] != "float"
    ]
    v_no_flt = evaluate_watch_readiness(b_no_flt, rec_flt)
    assert v_no_flt.ready is False
    assert v_no_flt.unknown_missing_count == 1
    assert ReasonCode.COVERAGE_UNEXPLAINED.value in v_no_flt.blocking_codes
    bad0 = next(r for r in v_no_flt.records if r.instrument_id == "vi2_multi_0000")
    assert bad0.coverage_class is CoverageClass.UNKNOWN_MISSING
    assert bad0.exclusion_code == "missing_float_shares"

    # Also verify run_watch_day records blocked and publishes NO snapshot
    store = DeskStore(tmp_path / "g08.sqlite3")
    store.open_desk()
    try:
        rev = ensure_watch_binding(store, WS, rec_flt)
        bid = watch_config(WS, rec_flt).binding_id
        res = run_watch_day(
            store, workspace_id=WS, binding_id=bid, revision=rev,
            session_date=b_no_flt.session_date, recipe=rec_flt, bundle=b_no_flt,
            mode=Mode.REPLAY, observed_at="2026-12-14T10:00:00Z",
        )
        assert res["status"] == "blocked" and res["published"] is False and res["snapshotId"] is None
    finally:
        store.close()

    # 2) Float share row with missing knownAt -> INVALID and blocks
    b_null_ka = copy.deepcopy(base_bundle)
    for row in b_null_ka.shares["vi2_multi_0001"]["rows"]:
        if row["kind"] == "float":
            row["knownAt"] = None
    v_null_ka = evaluate_watch_readiness(b_null_ka, rec_flt)
    assert v_null_ka.ready is False and v_null_ka.invalid_count == 1
    bad1 = next(r for r in v_null_ka.records if r.instrument_id == "vi2_multi_0001")
    assert bad1.coverage_class is CoverageClass.INVALID and bad1.exclusion_code == "invalid_shares_row"

    # 3) Missing bar on session day without trusted suspension evidence -> UNKNOWN_MISSING and blocks
    b_miss_bar = copy.deepcopy(base_bundle)
    b_miss_bar.bars["vi2_multi_0002"]["dates"].pop()
    b_miss_bar.bars["vi2_multi_0002"]["close"].pop()
    b_miss_bar.bars["vi2_multi_0002"]["volume"].pop()
    v_miss_bar = evaluate_watch_readiness(b_miss_bar, rec_flt)
    assert v_miss_bar.ready is False and v_miss_bar.unknown_missing_count == 1
    assert ReasonCode.SIGNAL_STALE.value in v_miss_bar.blocking_codes
    bad2 = next(r for r in v_miss_bar.records if r.instrument_id == "vi2_multi_0002")
    assert bad2.exclusion_code == "missing_bar_on_session"

    # 4) Formal CSI300 recipes enforce expected_constituent_count=300 (24 stocks must block)
    for formal_300 in (CSI300_LOWVOL_V1, CSI300_LOW_TURNOVER_V1, CSI300_MOMENTUM_12_1_V1):
        v_small = evaluate_watch_readiness(base_bundle, formal_300)
        assert v_small.ready is False
        assert ReasonCode.COVERAGE_UNEXPLAINED.value in v_small.blocking_codes


def test_desk_dashboard_five_recipes_unique_bindings_and_no_history_mislink(tmp_path):
    store = DeskStore(tmp_path / "desk-5.sqlite3")
    store.open_desk()
    try:
        # Pre-seed an imported #8 history binding (decision/simulation channels, no watch)
        hist_bid = "11111111-1111-5111-8111-111111111111"
        hist_cfg = BindingConfig(
            binding_id=hist_bid,
            object_id=LOWVOL_DAILY_V1.derived_from["strategyObjectId"],
            baseline_run_id=LOWVOL_DAILY_V1.derived_from["baselineRunId"],
            source_digest=content_digest({"hist": 8}),
            params_digest=content_digest({"params": 8}),
            settings_digest=content_digest({"settings": 8}),
            engine_identity="quant-history/1",
            adapter_kind=AdapterKind.RANKED_TARGETS,
            market="CN",
            timezone="Asia/Shanghai",
            channels=frozenset({Channel.DECISION, Channel.SIMULATION}),
        )
        store.create_binding(WS, hist_cfg)

        # Register watch bindings for active built-in recipes and check idempotency
        for recipe in RECIPES.values():
            rev1 = ensure_watch_binding(store, WS, recipe)
            rev2 = ensure_watch_binding(store, WS, recipe)
            assert rev1 == 1 and rev2 == 1

        dash = store.dashboard(WS)
        recipes_by_id = {r["recipeId"]: r for r in dash["recipes"]}
        assert len(recipes_by_id) == len(RECIPES)
        assert set(recipes_by_id) == set(RECIPES)

        watch_bids = [r["bindingId"] for r in dash["recipes"]]
        assert len(set(watch_bids)) == len(RECIPES)
        assert hist_bid not in set(watch_bids)

        # #8 links to its imported Quant history; the 2026-12 styles never mislink to #8
        assert recipes_by_id["lowvol-daily-v1"]["historyBindingId"] == hist_bid
        for style_id in ("csi300-low-turnover-v1", "csi500-high-250-v1"):
            assert recipes_by_id[style_id]["historyBindingId"] is None
        # A de-registered recipe can still be bound explicitly (research use) without ever mislinking to #8
        assert ensure_watch_binding(store, WS, CSI300_LOWVOL_V1) == 1
        assert watch_config(WS, CSI300_LOWVOL_V1).binding_id != hist_bid
        assert "csi300-lowvol-v1" not in recipes_by_id
    finally:
        store.close()
