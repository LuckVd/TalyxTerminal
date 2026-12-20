#!/usr/bin/env python3
"""Ten style-distinct A-share watch strategies: pre-registered offline backtest (read-only, point-in-time).

Run from the repository root::

    .venv/bin/python -m scripts.style_study [--out output/ten-styles-study-YYYYMMDD] [--skip-lookahead-check]

Methodology is identical to the 2026-12-14 candidate study (``output/recommendation-study/``) so numbers stay
comparable: month-end cross-section → MAD3 clip → Z-Score → industry(+size) neutralization → Top-N equal weight,
entered at the next session's open, held one month, costs = 3bp commission + 5bp slippage each side + stamp duty
(10bp before 2023-08-28, 5bp after) on sells. Benchmarks: equal-weight pool (gross) and the index price series.

The ten styles, their pools, windows and rank directions are fixed below *before* any result is read; the
"alt pool" rows are a labelled sensitivity, not a second chance at a better number. The promotion gate
(``GATE``) is likewise fixed up front; a style is only a candidate for the daily watch desk when every gate passes.
"""

from __future__ import annotations

import argparse
import json
import math
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from scripts.style_study_panel import (  # noqa: E402
    SHANGHAI,
    CandidateSpec,
    ReadOnlyMarketPanel,
    compute_perf_metrics,
    compute_quintile_cagrs,
    compute_rank_ic_stats,
    index_benchmark_cagr,
    month_end_signal_indices,
    simulate_monthly_portfolio,
    subperiod_metrics,
    verify_parity_with_production,
    verify_zero_lookahead,
)

PANEL_START = "2017-06-01"
SIGNAL_START_YM = "2018-12"
SIGNAL_END_YM = "2026-11"  # last complete month; December trades out to the panel end
PARITY_SESSION = "2026-12-18"
LOOKAHEAD_CUTOFF = "2024-06-28"
SUB1 = ("2019-01-01", "2022-12-31")
SUB2 = ("2023-01-01", "2026-12-31")

# Promotion gate (fixed before results are read).
GATE: dict[str, dict[str, Any]] = {
    "excessEwNet>0": {"field": "excessEwNet", "op": ">", "value": 0.0},
    "sharpeRf0>=0.50": {"field": "sharpeRf0", "op": ">=", "value": 0.50},
    "maxDd>=-35%": {"field": "maxDd", "op": ">=", "value": -0.35},
    "ic20MonthlyTstat>=2": {"field": "ic20MonthlyTstat", "op": ">=", "value": 2.0},
    "sub19_22_excessEw>-3%": {"field": "sub19_22_excessEw", "op": ">", "value": -0.03},
    "sub23_26_excessEw>-3%": {"field": "sub23_26_excessEw", "op": ">", "value": -0.03},
}


def _gate_pass(record: dict[str, Any], lookahead_ok: bool) -> tuple[bool, list[str]]:
    failed: list[str] = []
    for name, rule in GATE.items():
        v = record.get(rule["field"])
        if v is None or not math.isfinite(float(v)):
            failed.append(name)
            continue
        ok = float(v) > rule["value"] if rule["op"] == ">" else float(v) >= rule["value"]
        if not ok:
            failed.append(name)
    if not lookahead_ok:
        failed.append("lookaheadG07BitExact")
    return (not failed), failed


# ── Pre-registered styles ─────────────────────────────────────────────────────────────────────────────────────────
CSI500, CSI300 = "000905.SH", "000300.SH"

BASELINE = CandidateSpec(
    candidate_id="lowvol-daily-v1",
    name="#8 中证500 低波动 Top20（生产基线）",
    index_symbol=CSI500,
    factor_kind="rolling_return_std",
    rank_direction="asc",
    top_n=20,
    warmup_bars=250,
    style_tag="低波防御（生产中）",
    formula_desc="Std(ret, 250) [asc]",
    params={"window": 250},
    group="baseline",
)

STYLES: tuple[CandidateSpec, ...] = (
    CandidateSpec(
        candidate_id="csi300-lowvol-v1",
        name="沪深300 低波动蓝筹 Top15",
        index_symbol=CSI300,
        factor_kind="rolling_return_std",
        rank_direction="asc",
        top_n=15,
        warmup_bars=250,
        style_tag="S1 低波防御",
        formula_desc="Std(ret, 250) [asc]",
        params={"window": 250},
        group="style",
        alt_pool=CSI500,
    ),
    CandidateSpec(
        candidate_id="csi300-momentum-12-1-v1",
        name="沪深300 12–1 中期动量 Top15",
        index_symbol=CSI300,
        factor_kind="momentum_skip",
        rank_direction="desc",
        top_n=15,
        warmup_bars=250,
        style_tag="S2 中期动量",
        formula_desc="Close(t-20)/Close(t-250)-1 [desc]",
        params={"lookback": 250, "skip": 20},
        group="style",
        alt_pool=CSI500,
    ),
    CandidateSpec(
        candidate_id="csi300-low-turnover-flt-v1",
        name="沪深300 低换手蓝筹 Top15（流通股本）",
        index_symbol=CSI300,
        factor_kind="mean_turnover",
        rank_direction="asc",
        top_n=15,
        warmup_bars=20,
        style_tag="S3 低换手",
        formula_desc="Log(Mean(volume/float_shares, 20)) [asc]",
        params={
            "window": 20,
            "min_periods": 10,
            "use_log": True,
            "shares_kind": "float",
            "split_adj_shares": True,
        },
        group="style",
        alt_pool=CSI500,
    ),
    CandidateSpec(
        candidate_id="csi300-dividend-ttm-v1",
        name="沪深300 红利 Top15（TTM 股息率）",
        index_symbol=CSI300,
        factor_kind="dividend_yield_ttm",
        rank_direction="desc",
        top_n=15,
        warmup_bars=20,
        style_tag="S4 红利价值",
        formula_desc="TTM(242 sessions) cash dividends per current share / close [desc]",
        params={"window": 242},
        group="style",
        alt_pool=CSI500,
    ),
    CandidateSpec(
        candidate_id="csi500-reversal-20d-v1",
        name="中证500 短期反转 Top20（20 日）",
        index_symbol=CSI500,
        factor_kind="return_reversal",
        rank_direction="desc",
        top_n=20,
        warmup_bars=20,
        style_tag="S5 短期反转",
        formula_desc="-(Close(t)/Close(t-20)-1) [desc]",
        params={"lookback": 20},
        group="style",
        alt_pool=CSI300,
    ),
    CandidateSpec(
        candidate_id="csi500-small-cap-v1",
        name="中证500 小市值 Top20（行业内）",
        index_symbol=CSI500,
        factor_kind="log_market_cap",
        rank_direction="asc",
        top_n=20,
        warmup_bars=0,
        style_tag="S6 小市值",
        formula_desc="ln(close × outstanding shares) [asc], industry-neutral only",
        params={},
        group="style",
        alt_pool=CSI300,
        neutralize="industry",
    ),
    CandidateSpec(
        candidate_id="csi500-high-250-v1",
        name="中证500 52 周新高 Top20",
        index_symbol=CSI500,
        factor_kind="high_proximity",
        rank_direction="desc",
        top_n=20,
        warmup_bars=250,
        style_tag="S7 52周新高（趋势突破）",
        formula_desc="Close(t)/Max(Close, 250)-1 [desc]",
        params={"lookback": 250},
        group="style",
        alt_pool=CSI300,
    ),
    CandidateSpec(
        candidate_id="csi500-volume-dryup-v1",
        name="中证500 地量缩量 Top20（5 日/120 日换手比）",
        index_symbol=CSI500,
        factor_kind="volume_ratio",
        rank_direction="asc",
        top_n=20,
        warmup_bars=120,
        style_tag="S8 地量缩量",
        formula_desc="Log(Mean(turnover, 5)/Mean(turnover, 120)) [asc]",
        params={"short_window": 5, "long_window": 120, "shares_kind": "outstanding"},
        group="style",
        alt_pool=CSI300,
    ),
    CandidateSpec(
        candidate_id="csi500-low-skew-v1",
        name="中证500 低偏度 Top20（120 日）",
        index_symbol=CSI500,
        factor_kind="return_skew",
        rank_direction="asc",
        top_n=20,
        warmup_bars=120,
        style_tag="S9 低偏度（反彩票）",
        formula_desc="Skew(ret, 120) [asc]",
        params={"window": 120},
        group="style",
        alt_pool=CSI300,
    ),
    CandidateSpec(
        candidate_id="csi500-amihud-v1",
        name="中证500 非流动性 Top20（Amihud 20 日）",
        index_symbol=CSI500,
        factor_kind="amihud_illiq",
        rank_direction="desc",
        top_n=20,
        warmup_bars=20,
        style_tag="S10 非流动性溢价",
        formula_desc="Mean(|ret| / (volume × close), 20) × 1e8 [desc]",
        params={"window": 20},
        group="style",
        alt_pool=CSI300,
    ),
)


def _with_pool(spec: CandidateSpec, pool: str) -> CandidateSpec:
    import dataclasses

    return dataclasses.replace(
        spec, candidate_id=f"{spec.candidate_id}@{pool}", index_symbol=pool, group="sensitivity"
    )


def evaluate_spec(
    spec: CandidateSpec,
    panel: ReadOnlyMarketPanel,
    *,
    monthly_sig_idx: list[int],
    daily_eval_idx: list[int],
    benchmarks: dict[str, Any],
    baseline_tops: dict[int, set[str]] | None,
    baseline_ret: np.ndarray | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    all_scores = panel.compute_scores_on_dates(
        spec, sorted(set(monthly_sig_idx) | set(daily_eval_idx))
    )
    monthly_scores = {ti: all_scores[ti] for ti in monthly_sig_idx}
    daily_scores = {ti: all_scores[ti] for ti in daily_eval_idx}

    ic_daily = compute_rank_ic_stats(panel, daily_scores, spec.rank_direction, holding=20, delay=1)
    ic_monthly = compute_rank_ic_stats(
        panel, monthly_scores, spec.rank_direction, holding=20, delay=1
    )
    q_cagrs = compute_quintile_cagrs(panel, monthly_scores, spec.rank_direction)

    reb_targets = {ti: monthly_scores[ti][1] for ti in monthly_sig_idx}
    sim_net = simulate_monthly_portfolio(panel, reb_targets, apply_costs=True)
    sim_gross = simulate_monthly_portfolio(panel, reb_targets, apply_costs=False)
    m_net = compute_perf_metrics(sim_net["dates"], sim_net["nav"], sim_net["daily_ret"])
    m_gross = compute_perf_metrics(sim_gross["dates"], sim_gross["nav"], sim_gross["daily_ret"])

    sub1 = subperiod_metrics(sim_net["dates"], sim_net["nav"], sim_net["daily_ret"], *SUB1)
    sub2 = subperiod_metrics(sim_net["dates"], sim_net["nav"], sim_net["daily_ret"], *SUB2)

    bm = benchmarks[spec.index_symbol]
    excess_ew_net = m_net["cagr"] - bm["ew_metrics"]["cagr"]
    excess_ew_gross = m_gross["cagr"] - bm["ew_metrics"]["cagr"]
    idx_d0, idx_d1 = bm["index_span"]
    m_net_idx_span = subperiod_metrics(
        sim_net["dates"], sim_net["nav"], sim_net["daily_ret"], idx_d0, idx_d1
    )
    excess_idx_net = m_net_idx_span["cagr"] - bm["index_cagr"]
    excess_ew_19_22 = sub1["cagr"] - bm["ew_sub_19_22"]["cagr"]
    excess_ew_23_26 = sub2["cagr"] - bm["ew_sub_23_26"]["cagr"]

    yearly_net: dict[str, float] = {}
    win_years = 0
    for y in range(2019, 2027):
        sm = subperiod_metrics(
            sim_net["dates"], sim_net["nav"], sim_net["daily_ret"], f"{y}-01-01", f"{y}-12-31"
        )
        em = subperiod_metrics(
            bm["ew_sim"]["dates"],
            bm["ew_sim"]["nav"],
            bm["ew_sim"]["daily_ret"],
            f"{y}-01-01",
            f"{y}-12-31",
        )
        yearly_net[str(y)] = sm["total_ret"]
        if sm["total_ret"] > em["total_ret"]:
            win_years += 1

    top_iids_by_ti = {ti: {panel.iids[c] for c in reb_targets[ti]} for ti in monthly_sig_idx}
    if spec.group == "baseline" or baseline_tops is None or baseline_ret is None:
        overlap_pct, corr_with_8 = float("nan"), float("nan")
    else:
        overlaps = [
            len(top_iids_by_ti[ti] & baseline_tops.get(ti, set())) / max(len(top_iids_by_ti[ti]), 1)
            for ti in monthly_sig_idx
        ]
        overlap_pct = float(np.mean(overlaps))
        n = min(len(sim_net["daily_ret"]), len(baseline_ret))
        corr_with_8 = float(np.corrcoef(sim_net["daily_ret"][-n:], baseline_ret[-n:])[0, 1])

    avg_ranked = float(
        np.mean([int(np.sum(np.isfinite(monthly_scores[ti][0]))) for ti in monthly_sig_idx])
    )
    ti_latest = daily_eval_idx[-1]
    latest_scores, latest_top = all_scores[ti_latest]
    latest_sample = [
        {
            "rank": r + 1,
            "symbol": panel.symbols[c],
            "name": panel.names[c],
            "score": round(float(latest_scores[c]), 4),
        }
        for r, c in enumerate(latest_top[:10])
    ]

    record = {
        "candidateId": spec.candidate_id,
        "name": spec.name,
        "group": spec.group,
        "indexSymbol": spec.index_symbol,
        "styleTag": spec.style_tag,
        "formula": spec.formula_desc,
        "rankDirection": spec.rank_direction,
        "neutralize": spec.neutralize,
        "topN": spec.top_n,
        "warmupBars": spec.warmup_bars,
        "params": spec.params,
        "avgRankedCount": round(avg_ranked, 1),
        "ic20DailyMean": ic_daily["mean"],
        "ic20DailyICIR": ic_daily["icir"],
        "ic20MonthlyMean": ic_monthly["mean"],
        "ic20MonthlyICIR": ic_monthly["icir"],
        "ic20MonthlyTstat": ic_monthly["tstat"],
        "ic20MonthlyWinRate": ic_monthly["win_rate"],
        "quintileCagrGross": q_cagrs,
        "quintileSpreadQ1Q5": q_cagrs[0] - q_cagrs[4],
        "cagrNet": m_net["cagr"],
        "cagrGross": m_gross["cagr"],
        "excessEwNet": excess_ew_net,
        "excessEwGross": excess_ew_gross,
        "excessIdxNet": excess_idx_net,
        "annVol": m_net["ann_vol"],
        "sharpeRf0": m_net["sharpe_rf0"],
        "sharpeRf2": m_net["sharpe_rf2"],
        "maxDd": m_net["max_dd"],
        "calmar": m_net["calmar"],
        "annOneWayTurnover": sim_net["ann_one_way_turnover"],
        "untradableBuyEvents": sim_net["untradable_buy_events"],
        "untradableSellEvents": sim_net["untradable_sell_events"],
        "overlapWith8": overlap_pct,
        "retCorrWith8": corr_with_8,
        "winYearsVsEw": f"{win_years}/8",
        "yearlyNet": yearly_net,
        "sub19_22_cagrNet": sub1["cagr"],
        "sub19_22_excessEw": excess_ew_19_22,
        "sub19_22_sharpeRf0": sub1["sharpe_rf0"],
        "sub23_26_cagrNet": sub2["cagr"],
        "sub23_26_excessEw": excess_ew_23_26,
        "sub23_26_sharpeRf0": sub2["sharpe_rf0"],
        f"latest{ti_latest and panel.dates[ti_latest].replace('-', '')}Top10": latest_sample,
    }
    extras = {
        "dates": sim_net["dates"],
        "daily_ret": sim_net["daily_ret"],
        "nav": sim_net["nav"],
        "top_iids_by_ti": top_iids_by_ti,
        "latest_date": panel.dates[ti_latest],
    }
    return record, extras


def fmt_row(r: dict[str, Any]) -> str:
    def f(v: float, pct: bool = True) -> str:
        if v is None or not math.isfinite(float(v)):
            return "—"
        return f"{float(v):+.2%}" if pct else f"{float(v):+.2f}"

    overlap = f"{r['overlapWith8']:.0%}" if math.isfinite(r["overlapWith8"]) else "—"
    corr = f"{r['retCorrWith8']:.2f}" if math.isfinite(r["retCorrWith8"]) else "—"
    return (
        f"| `{r['styleTag']}` | `{r['candidateId']}` | {r['indexSymbol']} | {r['topN']} | "
        f"{r['ic20MonthlyMean']:+.4f} (t={r['ic20MonthlyTstat']:+.2f}) | {r['quintileSpreadQ1Q5']:+.2%} | "
        f"{f(r['cagrNet'])} ({f(r['cagrGross'])}) | {f(r['excessEwNet'])} | {f(r['excessIdxNet'])} | "
        f"{f(r['sharpeRf0'], False)} / {f(r['sharpeRf2'], False)} | {f(r['maxDd'])} | {r['annOneWayTurnover']:.2f}x | "
        f"{f(r['sub19_22_excessEw'])} | {f(r['sub23_26_excessEw'])} | "
        f"{overlap} ({corr}) | {r['winYearsVsEw']} |"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out", default=None, help="output directory (default output/ten-styles-study-<today>)"
    )
    parser.add_argument(
        "--panel-end", default=None, help="last panel session (default: last stored session)"
    )
    parser.add_argument("--skip-lookahead-check", action="store_true")
    parser.add_argument(
        "--skip-sensitivity", action="store_true", help="skip the alternate-pool rows"
    )
    args = parser.parse_args()

    t0 = time.time()
    out_dir = (
        Path(args.out)
        if args.out
        else Path("output") / f"ten-styles-study-{datetime.now(SHANGHAI):%Y%m%d}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    print("[1/6] Loading read-only panels ...")
    panels: dict[str, ReadOnlyMarketPanel] = {}
    for sym in (CSI500, CSI300):
        panels[sym] = ReadOnlyMarketPanel(sym, panel_start=PANEL_START, panel_end=args.panel_end)
    panel_end = panels[CSI500].dates[-1]
    print(
        f"      panel end={panel_end}; CSI500 {len(panels[CSI500].iids)} stocks, CSI300 {len(panels[CSI300].iids)} stocks "
        f"({time.time() - t0:.0f}s)"
    )

    print(f"[2/6] Production parity check for the baseline on {PARITY_SESSION} ...")
    parity_session = PARITY_SESSION if PARITY_SESSION in panels[CSI500].date_to_idx else panel_end
    parity = verify_parity_with_production(panels[CSI500], BASELINE, parity_session)
    print(
        f"      Top20 exact order={parity.get('top20ExactOrderMatch')}, ranked={parity.get('ourRanked')}/{parity.get('prodRanked')}, "
        f"maxScoreDiff={parity.get('maxScoreDiff')}"
    )

    specs_primary = [BASELINE, *STYLES]
    specs_sens = [] if args.skip_sensitivity else [_with_pool(s, s.alt_pool) for s in STYLES]
    all_specs = [*specs_primary, *specs_sens]

    lookahead: dict[str, Any] = {}
    if not args.skip_lookahead_check:
        print(f"[3/6] G07 future-perturbation zero-lookahead test (cutoff={LOOKAHEAD_CUTOFF}) ...")
        for sym, pnl in panels.items():
            specs_here = [s for s in all_specs if s.index_symbol == sym]
            lookahead[sym] = verify_zero_lookahead(pnl, specs_here, LOOKAHEAD_CUTOFF)
            print(f"      {sym}: bit-exact={lookahead[sym]['allBitExact']}")
        assert all(v["allBitExact"] for v in lookahead.values()), f"Lookahead leak: {lookahead}"

    monthly_sig_idx = month_end_signal_indices(panels[CSI500].dates, SIGNAL_START_YM, SIGNAL_END_YM)
    daily_eval_idx = [
        i for i, d in enumerate(panels[CSI500].dates) if "2019-01-01" <= d <= panel_end
    ]
    sim_start_d = panels[CSI500].dates[monthly_sig_idx[0] + 1]
    print(
        f"[4/6] Window {sim_start_d} ~ {panel_end}: {len(monthly_sig_idx)} monthly rebalances, {len(daily_eval_idx)} daily sections"
    )

    benchmarks: dict[str, Any] = {}
    for sym, pnl in panels.items():
        ew_targets = {
            ti: list(np.flatnonzero(pnl.eligibility_mask(ti, 60))) for ti in monthly_sig_idx
        }
        ew_gross = simulate_monthly_portfolio(pnl, ew_targets, apply_costs=False)
        benchmarks[sym] = {
            "ew_sim": ew_gross,
            "ew_metrics": compute_perf_metrics(
                ew_gross["dates"], ew_gross["nav"], ew_gross["daily_ret"]
            ),
            "ew_sub_19_22": subperiod_metrics(
                ew_gross["dates"], ew_gross["nav"], ew_gross["daily_ret"], *SUB1
            ),
            "ew_sub_23_26": subperiod_metrics(
                ew_gross["dates"], ew_gross["nav"], ew_gross["daily_ret"], *SUB2
            ),
        }
        idx_cagr, idx_d0, idx_d1 = index_benchmark_cagr(pnl, sim_start_d, panel_end)
        benchmarks[sym]["index_cagr"], benchmarks[sym]["index_span"] = idx_cagr, (idx_d0, idx_d1)
        m = benchmarks[sym]["ew_metrics"]
        print(
            f"      {sym}: EW-pool CAGR={m['cagr']:.2%} Sharpe={m['sharpe_rf0']:.2f} MaxDD={m['max_dd']:.2%}; "
            f"index price CAGR={idx_cagr:.2%} ({idx_d0}~{idx_d1})"
        )

    print(
        f"[5/6] Evaluating {len(all_specs)} rows ({len(specs_primary)} primary + {len(specs_sens)} sensitivity) ..."
    )
    records: list[dict[str, Any]] = []
    series: dict[str, dict[str, Any]] = {}
    baseline_tops: dict[int, set[str]] | None = None
    baseline_ret: np.ndarray | None = None
    for spec in all_specs:
        t_s = time.time()
        rec, ex = evaluate_spec(
            spec,
            panels[spec.index_symbol],
            monthly_sig_idx=monthly_sig_idx,
            daily_eval_idx=daily_eval_idx,
            benchmarks=benchmarks,
            baseline_tops=baseline_tops,
            baseline_ret=baseline_ret,
        )
        if spec.group == "baseline":
            baseline_tops, baseline_ret = ex["top_iids_by_ti"], ex["daily_ret"]
        rec["lookaheadG07BitExact"] = (
            True
            if args.skip_lookahead_check
            else bool(
                lookahead[spec.index_symbol]["details"][spec.candidate_id]["bitExactScores"]
                and lookahead[spec.index_symbol]["details"][spec.candidate_id]["sameTopN"]
            )
        )
        if spec.group == "style":
            rec["gatePassed"], rec["gateFailed"] = _gate_pass(rec, rec["lookaheadG07BitExact"])
        else:
            rec["gatePassed"], rec["gateFailed"] = None, []
        records.append(rec)
        series[spec.candidate_id] = ex
        print(
            f"      [{spec.group:11s}] {spec.candidate_id:40s} ICm={rec['ic20MonthlyMean']:+.4f} (t={rec['ic20MonthlyTstat']:+.2f}) "
            f"Q1-Q5={rec['quintileSpreadQ1Q5']:+.2%} Net={rec['cagrNet']:+.2%} ExEW={rec['excessEwNet']:+.2%} "
            f"Sh0={rec['sharpeRf0']:+.2f} DD={rec['maxDd']:+.2%} Ovl8={rec['overlapWith8']:.0%} "
            f"gate={'PASS' if rec['gatePassed'] else ('—' if rec['gatePassed'] is None else 'fail ' + ','.join(rec['gateFailed']))} ({time.time() - t_s:.0f}s)"
        )

    # Correlation matrix + equal-weight combination of gate-passing styles with the baseline.
    primary_ids = [s.candidate_id for s in specs_primary]
    ref_dates = series[primary_ids[0]]["dates"]
    corr_ids = primary_ids
    rets = np.vstack([series[c]["daily_ret"] for c in corr_ids])
    corr = np.corrcoef(rets)
    passing = [r["candidateId"] for r in records if r["group"] == "style" and r["gatePassed"]]
    combos: dict[str, Any] = {}
    for name, members in (
        ("baseline_only", [BASELINE.candidate_id]),
        ("baseline_plus_passing", [BASELINE.candidate_id, *passing]),
        ("passing_only", passing),
    ):
        if not members:
            continue
        comb = np.mean([series[m]["daily_ret"] for m in members], axis=0)
        nav = np.cumprod(1.0 + comb)
        combos[name] = {"members": members, **compute_perf_metrics(ref_dates, nav, comb)}

    print("[6/6] Writing report ...")
    summary = {
        "generatedAt": datetime.now(SHANGHAI).isoformat(),
        "sampleWindow": {
            "start": sim_start_d,
            "end": panel_end,
            "monthlyRebalances": len(monthly_sig_idx),
            "dailyCrossSections": len(daily_eval_idx),
        },
        "gate": GATE,
        "parity": parity,
        "lookaheadCheckG07": lookahead,
        "benchmarks": {
            sym: {
                "ewCagr": bm["ew_metrics"]["cagr"],
                "ewSharpeRf0": bm["ew_metrics"]["sharpe_rf0"],
                "ewMaxDd": bm["ew_metrics"]["max_dd"],
                "indexCagr": bm["index_cagr"],
                "indexSpan": list(bm["index_span"]),
            }
            for sym, bm in benchmarks.items()
        },
        "results": records,
        "correlationPrimary": {"ids": corr_ids, "matrix": corr.round(3).tolist()},
        "passingStyles": passing,
        "combos": combos,
    }
    (out_dir / "results.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )
    # daily net returns + monthly picks for reproducibility
    (out_dir / "daily_returns.csv").write_text(
        "date,"
        + ",".join(corr_ids)
        + "\n"
        + "\n".join(
            f"{d}," + ",".join(f"{series[c]['daily_ret'][i]:.8f}" for c in corr_ids)
            for i, d in enumerate(ref_dates)
        )
        + "\n",
        encoding="utf-8",
    )
    spec_by_id = {s.candidate_id: s for s in all_specs}
    picks: dict[str, dict[str, list[str]]] = {}
    for c in corr_ids:
        pnl = panels[spec_by_id[c].index_symbol]
        picks[c] = {
            pnl.dates[ti]: sorted(pnl.symbols[pnl.iid_to_col[i]] for i in ids)
            for ti, ids in series[c]["top_iids_by_ti"].items()
        }
    (out_dir / "monthly_picks.json").write_text(
        json.dumps(picks, ensure_ascii=False), encoding="utf-8"
    )

    md: list[str] = [
        "# 十风格策略离线无前视回测报告",
        "",
        f"- 生成：{summary['generatedAt']}；样本期 `{sim_start_d}` ~ `{panel_end}`（{len(monthly_sig_idx)} 次月度换仓，{len(daily_eval_idx)} 个日频截面）",
        f"- 基准：中证500 等权池年化 {benchmarks[CSI500]['ew_metrics']['cagr']:.2%} / 指数价格 {benchmarks[CSI500]['index_cagr']:.2%}；"
        f"沪深300 等权池年化 {benchmarks[CSI300]['ew_metrics']['cagr']:.2%} / 指数价格 {benchmarks[CSI300]['index_cagr']:.2%}",
        f"- 生产一致性：基线 `lowvol-daily-v1` 在 `{parity.get('sessionDate')}` 与生产快照 Top20 顺序完全一致={parity.get('top20ExactOrderMatch')}，最大分值差={parity.get('maxScoreDiff'):.2e}",
        f"- 防前视扰动检验（G07，截断 `{LOOKAHEAD_CUTOFF}`）：全部 bit-exact={'是' if not lookahead else all(v['allBitExact'] for v in lookahead.values()) if lookahead else '跳过'}",
        "- 成本：双边佣金 3bp + 滑点 5bp + 卖出印花税（2023-08-28 前 10bp / 后 5bp）；月末截面 → MAD3 → Z-Score → 行业(+市值)中性化 → Top-N 等权 → 次日开盘成交、持有一个月",
        "- 晋级门槛（事先固定）：" + "；".join(f"{k}" for k in GATE) + "；G07 bit-exact",
        "",
        "## 十风格主表（预登记口径）",
        "",
        "| 风格 | ID | 股票池 | TopN | 20日Rank IC 月均 (t) | Q1-Q5 毛年化 | 净年化(毛) | 超额EW池 | 超额指数 | Sharpe(0%/2%) | 最大回撤 | 年化换手 | 19-22超额EW | 23-26超额EW | 与#8重合(相关) | 跑赢EW年数 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in records:
        if r["group"] in ("baseline", "style"):
            md.append(fmt_row(r))
    md += ["", "## 晋级判定", "", "| 风格 | ID | 门槛 | 未通过项 |", "|---|---|---|---|"]
    for r in records:
        if r["group"] == "style":
            md.append(
                f"| `{r['styleTag']}` | `{r['candidateId']}` | {'**通过**' if r['gatePassed'] else '不通过'} | {', '.join(r['gateFailed']) or '—'} |"
            )
    if specs_sens:
        md += [
            "",
            "## 换池敏感性（同一公式改到另一股票池；仅作参考，不参与晋级）",
            "",
            "| 风格 | ID | 股票池 | TopN | 20日Rank IC 月均 (t) | Q1-Q5 毛年化 | 净年化(毛) | 超额EW池 | 超额指数 | Sharpe(0%/2%) | 最大回撤 | 年化换手 | 19-22超额EW | 23-26超额EW | 与#8重合(相关) | 跑赢EW年数 |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for r in records:
            if r["group"] == "sensitivity":
                md.append(fmt_row(r))
    md += [
        "",
        "## 日收益相关矩阵（主表口径）",
        "",
        "| | " + " | ".join(corr_ids) + " |",
        "|---|" + "---|" * len(corr_ids),
    ]
    for i, cid in enumerate(corr_ids):
        md.append(f"| `{cid}` | " + " | ".join(f"{v:.2f}" for v in corr[i]) + " |")
    md += [
        "",
        "## 等权组合（净收益）",
        "",
        "| 组合 | 成员 | 净年化 | Sharpe(0%/2%) | 最大回撤 | Calmar | 年化波动 |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for name, c in combos.items():
        md.append(
            f"| `{name}` | {', '.join(f'`{m}`' for m in c['members'])} | {c['cagr']:+.2%} | {c['sharpe_rf0']:+.2f} / {c['sharpe_rf2']:+.2f} | "
            f"{c['max_dd']:+.2%} | {c['calmar']:.2f} | {c['ann_vol']:.2%} |"
        )
    md += ["", f"## 最新截面（{series[primary_ids[0]]['latest_date']}）各风格 Top10", ""]
    for r in records:
        if r["group"] in ("baseline", "style"):
            key = next(k for k in r if k.startswith("latest") and k.endswith("Top10"))
            md.append(
                f"- **{r['styleTag']}** `{r['candidateId']}`："
                + "；".join(f"{s['symbol']} {s['name']} ({s['score']})" for s in r[key])
            )
    (out_dir / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"Done in {time.time() - t0:.0f}s → {out_dir}/report.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
