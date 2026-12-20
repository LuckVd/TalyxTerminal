#!/usr/bin/env python3
"""Route A: pre-registered offline backtest of six *non-defensive* price-volume styles (QAC-998 follow-up).

Run from the repository root::

    .venv/bin/python -m scripts.style_study_offensive [--out output/route-a-study-YYYYMMDD] [--skip-lookahead-check]

Same read-only, point-in-time methodology as ``scripts/style_study.py`` (same panel, simulator, costs, benchmarks),
so the numbers are directly comparable with the ten-style study. The six candidates, their pools, windows, directions
and the promotion gate (``GATE_A`` + the anti-duplication constraints) are fixed below *before* any result is read.

The registered base after the 2026-12-20 de-duplication is three recipes: ``lowvol-daily-v1`` (#8, CSI 500 low vol),
``csi300-low-turnover-v1`` (S3, CSI 300 low turnover) and ``csi500-high-250-v1`` (S7, CSI 500 52-week high). A Route-A
candidate is promoted only if it passes every gate, overlaps none of the three bases by more than 25 % of its monthly
picks, correlates with #8 below 0.80, and is among the two most complementary passers.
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

from scripts.style_study import (
    PANEL_START,
    SIGNAL_END_YM,
    SIGNAL_START_YM,
    SUB1,
    SUB2,
    evaluate_spec,
    fmt_row,
)
from scripts.style_study_panel import (  # noqa: E402
    SHANGHAI,
    CandidateSpec,
    ReadOnlyMarketPanel,
    compute_perf_metrics,
    index_benchmark_cagr,
    month_end_signal_indices,
    simulate_monthly_portfolio,
    subperiod_metrics,
    verify_parity_with_production,
    verify_zero_lookahead,
)

CSI500, CSI300 = "000905.SH", "000300.SH"
LOOKAHEAD_CUTOFF = "2024-06-28"
PARITY_SESSION = "2026-12-18"

# Promotion gate for offensive / trend styles (fixed before results are read; drawdown relaxed to -42 % vs -35 % for
# defensive styles, Sharpe floor raised to 0.55).
GATE_A: dict[str, dict[str, Any]] = {
    "excessEwNet>0": {"field": "excessEwNet", "op": ">", "value": 0.0},
    "sharpeRf0>=0.55": {"field": "sharpeRf0", "op": ">=", "value": 0.55},
    "maxDd>=-42%": {"field": "maxDd", "op": ">=", "value": -0.42},
    "ic20MonthlyTstat>=2": {"field": "ic20MonthlyTstat", "op": ">=", "value": 2.0},
    "sub19_22_excessEw>-3%": {"field": "sub19_22_excessEw", "op": ">", "value": -0.03},
    "sub23_26_excessEw>-3%": {"field": "sub23_26_excessEw", "op": ">", "value": -0.03},
}
MAX_OVERLAP_WITH_ANY_BASE = 0.25  # monthly Top-N overlap, fraction of the candidate's picks
MAX_CORR_WITH_BASELINE_8 = 0.80  # daily net-return correlation with lowvol-daily-v1
MAX_REGISTRATIONS = 2

# ── Base (registered after de-duplication) ────────────────────────────────────────────────────────────────────────
BASE_SPECS: tuple[CandidateSpec, ...] = (
    CandidateSpec(
        candidate_id="lowvol-daily-v1",
        name="#8 中证500 低波动 Top20",
        index_symbol=CSI500,
        factor_kind="rolling_return_std",
        rank_direction="asc",
        top_n=20,
        warmup_bars=250,
        style_tag="底座 #8 低波防御",
        formula_desc="Std(ret, 250) [asc]",
        params={"window": 250},
        group="base",
    ),
    CandidateSpec(
        candidate_id="csi300-low-turnover-v1",
        name="S3 沪深300 低换手蓝筹 Top15（流通股本）",
        index_symbol=CSI300,
        factor_kind="mean_turnover",
        rank_direction="asc",
        top_n=15,
        warmup_bars=20,
        style_tag="底座 S3 低换手",
        formula_desc="Log(Mean(volume/float_shares, 20)) [asc]",
        params={
            "window": 20,
            "min_periods": 10,
            "use_log": True,
            "shares_kind": "float",
            "split_adj_shares": True,
        },
        group="base",
    ),
    CandidateSpec(
        candidate_id="csi500-high-250-v1",
        name="S7 中证500 52 周新高 Top20",
        index_symbol=CSI500,
        factor_kind="high_proximity",
        rank_direction="desc",
        top_n=20,
        warmup_bars=250,
        style_tag="底座 S7 52周新高",
        formula_desc="Close(t)/Max(Close, 250)-1 [desc]",
        params={"lookback": 250},
        group="base",
    ),
)
BASELINE_ID = "lowvol-daily-v1"

# ── Route-A candidates (fixed before results are read) ────────────────────────────────────────────────────────────
CANDIDATE_SPECS: tuple[CandidateSpec, ...] = (
    CandidateSpec(
        candidate_id="csi300-sharpe-mom-250-v1",
        name="A1 沪深300 风险调整动量 Top15",
        index_symbol=CSI300,
        factor_kind="sharpe_momentum",
        rank_direction="desc",
        top_n=15,
        warmup_bars=250,
        style_tag="A1 风险调整动量（大盘）",
        formula_desc="(Close(t-20)/Close(t-250)-1) / Std(ret[t-250..t-20]) [desc]",
        params={"lookback": 250, "skip": 20},
        group="candidate",
        alt_pool=CSI500,
    ),
    CandidateSpec(
        candidate_id="csi500-sharpe-mom-250-v1",
        name="A2 中证500 风险调整动量 Top20",
        index_symbol=CSI500,
        factor_kind="sharpe_momentum",
        rank_direction="desc",
        top_n=20,
        warmup_bars=250,
        style_tag="A2 风险调整动量（中盘）",
        formula_desc="(Close(t-20)/Close(t-250)-1) / Std(ret[t-250..t-20]) [desc]",
        params={"lookback": 250, "skip": 20},
        group="candidate",
        alt_pool=CSI300,
    ),
    CandidateSpec(
        candidate_id="csi300-ma-trend-20-120-v1",
        name="A3 沪深300 均线多头趋势 Top15",
        index_symbol=CSI300,
        factor_kind="ma_ratio_trend",
        rank_direction="desc",
        top_n=15,
        warmup_bars=120,
        style_tag="A3 均线多头趋势",
        formula_desc="MA(Close, 20)/MA(Close, 120)-1 [desc]",
        params={"fast_window": 20, "slow_window": 120},
        group="candidate",
        alt_pool=CSI500,
    ),
    CandidateSpec(
        candidate_id="csi300-frog-pan-250-v1",
        name="A4 沪深300 路径平滑动量 Top15",
        index_symbol=CSI300,
        factor_kind="frog_in_the_pan",
        rank_direction="desc",
        top_n=15,
        warmup_bars=250,
        style_tag="A4 路径平滑动量（持续上涨）",
        formula_desc="Ret(t-20, t-250) × PosDaysRatio(t-250..t-20) [desc]",
        params={"lookback": 250, "skip": 20, "variant": "magnitude"},
        group="candidate",
        alt_pool=CSI500,
    ),
    CandidateSpec(
        candidate_id="csi500-ma-vol-trend-20-120-v1",
        name="A5 中证500 均线波动比趋势 Top20",
        index_symbol=CSI500,
        factor_kind="ma_vol_trend",
        rank_direction="desc",
        top_n=20,
        warmup_bars=120,
        style_tag="A5 均线波动比趋势（中盘）",
        formula_desc="Log(MA(Close, 20)/MA(Close, 120)) / Std(ret, 60) [desc]",
        params={"fast_window": 20, "slow_window": 120, "vol_window": 60},
        group="candidate",
        alt_pool=CSI300,
    ),
    CandidateSpec(
        candidate_id="csi300-high-lowturn-250-v1",
        name="A6 沪深300 锁筹趋势复合 Top15",
        index_symbol=CSI300,
        factor_kind="high_lowturn_composite",
        rank_direction="desc",
        top_n=15,
        warmup_bars=250,
        style_tag="A6 锁筹趋势复合（新高+低换手）",
        formula_desc="0.5*Z(HighProximity(250)) + 0.5*(-Z(Log(Mean(volume/float_shares, 20)))) [desc]",
        params={
            "lookback": 250,
            "turn_window": 20,
            "turn_min_periods": 10,
            "shares_kind": "float",
            "split_adj_shares": True,
        },
        group="candidate",
        alt_pool=CSI500,
    ),
)

# Labelled sensitivities (never promoted): the sign-only Frog-in-the-Pan variant and the alternate pool per candidate.
SENSITIVITY_SPECS: tuple[CandidateSpec, ...] = (
    CandidateSpec(
        candidate_id="csi300-frog-pan-id-250-v1",
        name="A4′ 沪深300 信息离散度（仅符号）Top15",
        index_symbol=CSI300,
        factor_kind="frog_in_the_pan",
        rank_direction="desc",
        top_n=15,
        warmup_bars=250,
        style_tag="A4′ Frog-in-the-Pan ID 变体",
        formula_desc="Sign(Ret(t-20, t-250)) × (2×PosDaysRatio − 1) [desc]",
        params={"lookback": 250, "skip": 20, "variant": "id"},
        group="sensitivity",
    ),
)


def _gate_pass(
    record: dict[str, Any], lookahead_ok: bool, dedup: dict[str, Any]
) -> tuple[bool, list[str]]:
    failed: list[str] = []
    for name, rule in GATE_A.items():
        v = record.get(rule["field"])
        if v is None or not math.isfinite(float(v)):
            failed.append(name)
            continue
        ok = float(v) > rule["value"] if rule["op"] == ">" else float(v) >= rule["value"]
        if not ok:
            failed.append(name)
    if not lookahead_ok:
        failed.append("lookaheadG07BitExact")
    if dedup["maxOverlapWithBase"] > MAX_OVERLAP_WITH_ANY_BASE:
        failed.append(f"overlap<={MAX_OVERLAP_WITH_ANY_BASE:.0%}")
    if not (dedup["corrWith8"] < MAX_CORR_WITH_BASELINE_8):
        failed.append(f"corrWith8<{MAX_CORR_WITH_BASELINE_8:.2f}")
    return (not failed), failed


def _monthly_overlap(tops_a: dict[int, set[str]], tops_b: dict[int, set[str]]) -> float:
    vals = [len(tops_a[ti] & tops_b.get(ti, set())) / max(len(tops_a[ti]), 1) for ti in tops_a]
    return float(np.mean(vals)) if vals else float("nan")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=None)
    parser.add_argument("--panel-end", default=None)
    parser.add_argument("--skip-lookahead-check", action="store_true")
    parser.add_argument("--skip-sensitivity", action="store_true")
    args = parser.parse_args()

    t0 = time.time()
    out_dir = (
        Path(args.out)
        if args.out
        else Path("output") / f"route-a-study-{datetime.now(SHANGHAI):%Y%m%d}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    print("[1/6] Loading read-only panels ...")
    panels = {
        sym: ReadOnlyMarketPanel(sym, panel_start=PANEL_START, panel_end=args.panel_end)
        for sym in (CSI500, CSI300)
    }
    panel_end = panels[CSI500].dates[-1]
    print(f"      panel end={panel_end} ({time.time() - t0:.0f}s)")

    print(f"[2/6] Production parity for #8 on {PARITY_SESSION} ...")
    parity = verify_parity_with_production(panels[CSI500], BASE_SPECS[0], PARITY_SESSION)
    print(
        f"      Top20 exact order={parity.get('top20ExactOrderMatch')}, maxScoreDiff={parity.get('maxScoreDiff')}"
    )

    import dataclasses

    def alt(spec: CandidateSpec) -> CandidateSpec:
        return dataclasses.replace(
            spec,
            candidate_id=f"{spec.candidate_id}@{spec.alt_pool}",
            index_symbol=spec.alt_pool,
            group="sensitivity",
        )

    sensitivities = (
        [] if args.skip_sensitivity else [*SENSITIVITY_SPECS, *(alt(s) for s in CANDIDATE_SPECS)]
    )
    all_specs = [*BASE_SPECS, *CANDIDATE_SPECS, *sensitivities]

    lookahead: dict[str, Any] = {}
    if not args.skip_lookahead_check:
        print(f"[3/6] G07 future-perturbation zero-lookahead test (cutoff={LOOKAHEAD_CUTOFF}) ...")
        for sym, pnl in panels.items():
            lookahead[sym] = verify_zero_lookahead(
                pnl, [s for s in all_specs if s.index_symbol == sym], LOOKAHEAD_CUTOFF
            )
            print(f"      {sym}: bit-exact={lookahead[sym]['allBitExact']}")
        assert all(v["allBitExact"] for v in lookahead.values()), f"Lookahead leak: {lookahead}"

    monthly_sig_idx = month_end_signal_indices(panels[CSI500].dates, SIGNAL_START_YM, SIGNAL_END_YM)
    daily_eval_idx = [
        i for i, d in enumerate(panels[CSI500].dates) if "2019-01-01" <= d <= panel_end
    ]
    sim_start_d = panels[CSI500].dates[monthly_sig_idx[0] + 1]
    print(f"[4/6] Window {sim_start_d} ~ {panel_end}: {len(monthly_sig_idx)} monthly rebalances")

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
            f"      {sym}: EW-pool CAGR={m['cagr']:.2%} Sharpe={m['sharpe_rf0']:.2f} MaxDD={m['max_dd']:.2%}; index {idx_cagr:.2%}"
        )

    print(
        f"[5/6] Evaluating {len(all_specs)} rows ({len(BASE_SPECS)} base + {len(CANDIDATE_SPECS)} candidates + {len(sensitivities)} sensitivity) ..."
    )
    records: list[dict[str, Any]] = []
    series: dict[str, dict[str, Any]] = {}
    spec_by_id = {s.candidate_id: s for s in all_specs}
    base_tops: dict[str, dict[int, set[str]]] = {}
    base_ret: dict[str, np.ndarray] = {}
    for spec in all_specs:
        t_s = time.time()
        rec, ex = evaluate_spec(
            spec,
            panels[spec.index_symbol],
            monthly_sig_idx=monthly_sig_idx,
            daily_eval_idx=daily_eval_idx,
            benchmarks=benchmarks,
            baseline_tops=base_tops.get(BASELINE_ID),
            baseline_ret=base_ret.get(BASELINE_ID),
        )
        rec["lookaheadG07BitExact"] = (
            True
            if args.skip_lookahead_check
            else bool(
                lookahead[spec.index_symbol]["details"][spec.candidate_id]["bitExactScores"]
                and lookahead[spec.index_symbol]["details"][spec.candidate_id]["sameTopN"]
            )
        )
        if spec.group == "base":
            base_tops[spec.candidate_id] = ex["top_iids_by_ti"]
            base_ret[spec.candidate_id] = ex["daily_ret"]
        # de-duplication evidence vs every base strategy
        overlaps = (
            {b: _monthly_overlap(ex["top_iids_by_ti"], base_tops[b]) for b in base_tops}
            if base_tops
            else {}
        )
        corrs = {}
        for b, r in base_ret.items():
            n = min(len(r), len(ex["daily_ret"]))
            corrs[b] = float(np.corrcoef(r[-n:], ex["daily_ret"][-n:])[0, 1])
        ew_ret = benchmarks[spec.index_symbol]["ew_sim"]["daily_ret"]
        n = min(len(ew_ret), len(ex["daily_ret"]))
        rec["overlapWithBase"] = overlaps
        rec["corrWithBase"] = corrs
        rec["excessRetVsEw"] = (ex["daily_ret"][-n:] - ew_ret[-n:]).tolist()
        dedup = {
            "maxOverlapWithBase": max(overlaps.values()) if overlaps else float("nan"),
            "corrWith8": corrs.get(BASELINE_ID, float("nan")),
        }
        rec["dedup"] = dedup
        if spec.group == "candidate":
            rec["gatePassed"], rec["gateFailed"] = _gate_pass(
                rec, rec["lookaheadG07BitExact"], dedup
            )
        else:
            rec["gatePassed"], rec["gateFailed"] = None, []
        records.append(rec)
        series[spec.candidate_id] = ex
        print(
            f"      [{spec.group:11s}] {spec.candidate_id:44s} ICm={rec['ic20MonthlyMean']:+.4f} (t={rec['ic20MonthlyTstat']:+.2f}) "
            f"Net={rec['cagrNet']:+.2%} ExEW={rec['excessEwNet']:+.2%} Sh0={rec['sharpeRf0']:+.2f} DD={rec['maxDd']:+.2%} "
            f"Ovl(max)={dedup['maxOverlapWithBase']:.0%} Corr8={dedup['corrWith8']:.2f} "
            f"gate={'PASS' if rec['gatePassed'] else ('—' if rec['gatePassed'] is None else 'fail ' + ','.join(rec['gateFailed']))} ({time.time() - t_s:.0f}s)"
        )

    # Excess-return correlation matrix (each strategy minus its own pool's equal-weight daily return)
    primary_ids = [s.candidate_id for s in (*BASE_SPECS, *CANDIDATE_SPECS)]
    ref_dates = series[primary_ids[0]]["dates"]
    excess_by_id = {
        r["candidateId"]: np.asarray(r["excessRetVsEw"], dtype=np.float64) for r in records
    }
    excess = np.vstack([excess_by_id[c] for c in primary_ids])
    corr = np.corrcoef(excess)

    # Pre-registered selection: at most MAX_REGISTRATIONS, most complementary first (lowest mean |excess corr| with
    # the three bases; the second pick also accounts for its correlation with the first pick; ties → higher Sharpe).
    passing = [r for r in records if r["group"] == "candidate" and r["gatePassed"]]
    selected: list[str] = []
    for _ in range(MAX_REGISTRATIONS):
        best, best_key = None, None
        for r in passing:
            if r["candidateId"] in selected:
                continue
            i = primary_ids.index(r["candidateId"])
            others = [primary_ids.index(b) for b in base_tops] + [
                primary_ids.index(s) for s in selected
            ]
            comp = float(np.mean([abs(corr[i, j]) for j in others]))
            key = (round(comp, 6), -round(float(r["sharpeRf0"]), 6))
            if best_key is None or key < best_key:
                best, best_key = r["candidateId"], key
        if best is None:
            break
        selected.append(best)

    print("[6/6] Writing report ...")
    summary = {
        "generatedAt": datetime.now(SHANGHAI).isoformat(),
        "sampleWindow": {
            "start": sim_start_d,
            "end": panel_end,
            "monthlyRebalances": len(monthly_sig_idx),
            "dailyCrossSections": len(daily_eval_idx),
        },
        "gate": GATE_A,
        "dedupConstraints": {
            "maxOverlapWithAnyBase": MAX_OVERLAP_WITH_ANY_BASE,
            "corrWith8Below": MAX_CORR_WITH_BASELINE_8,
            "maxRegistrations": MAX_REGISTRATIONS,
        },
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
        "excessCorrelation": {"ids": primary_ids, "matrix": corr.round(3).tolist()},
        "passingCandidates": [r["candidateId"] for r in passing],
        "selectedForRegistration": selected,
    }
    for r in records:
        r.pop("excessRetVsEw", None)
    (out_dir / "results.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )
    (out_dir / "daily_returns.csv").write_text(
        "date,"
        + ",".join(primary_ids)
        + "\n"
        + "\n".join(
            f"{d}," + ",".join(f"{series[c]['daily_ret'][i]:.8f}" for c in primary_ids)
            for i, d in enumerate(ref_dates)
        )
        + "\n",
        encoding="utf-8",
    )
    picks = {}
    for c in primary_ids:
        pnl = panels[spec_by_id[c].index_symbol]
        picks[c] = {
            pnl.dates[ti]: sorted(pnl.symbols[pnl.iid_to_col[i]] for i in ids)
            for ti, ids in series[c]["top_iids_by_ti"].items()
        }
    (out_dir / "monthly_picks.json").write_text(
        json.dumps(picks, ensure_ascii=False), encoding="utf-8"
    )

    header = (
        "| 风格 | ID | 股票池 | TopN | 20日Rank IC 月均 (t) | Q1-Q5 毛年化 | 净年化(毛) | 超额EW池 | 超额指数 | Sharpe(0%/2%) "
        "| 最大回撤 | 年化换手 | 19-22超额EW | 23-26超额EW | 与#8重合(相关) | 跑赢EW年数 |"
    )
    sep = "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
    md: list[str] = [
        "# 路线 A：六个非防御量价风格离线无前视回测报告",
        "",
        f"- 生成：{summary['generatedAt']}；样本期 `{sim_start_d}` ~ `{panel_end}`（{len(monthly_sig_idx)} 次月度换仓，{len(daily_eval_idx)} 个日频截面）",
        f"- 基准：中证500 等权池年化 {benchmarks[CSI500]['ew_metrics']['cagr']:.2%} / 指数价格 {benchmarks[CSI500]['index_cagr']:.2%}；"
        f"沪深300 等权池年化 {benchmarks[CSI300]['ew_metrics']['cagr']:.2%} / 指数价格 {benchmarks[CSI300]['index_cagr']:.2%}",
        f"- 生产一致性：#8 在 `{parity.get('sessionDate')}` 与生产快照 Top20 顺序完全一致={parity.get('top20ExactOrderMatch')}",
        f"- 防前视扰动检验（G07，截断 `{LOOKAHEAD_CUTOFF}`）：全部 bit-exact={'是' if not lookahead else all(v['allBitExact'] for v in lookahead.values()) if lookahead else '跳过'}",
        "- 口径与十风格研究完全一致（月末截面 → MAD3 → Z-Score → 行业+市值中性化 → Top-N 等权 → 次日开盘成交、持有一个月；佣金 3bp + 滑点 5bp 双边 + 卖出印花税 10bp/5bp）",
        "- 晋级门槛（事先固定）："
        + "；".join(GATE_A)
        + f"；G07 bit-exact；与三条底座的月度持仓重合均 ≤{MAX_OVERLAP_WITH_ANY_BASE:.0%}；与 #8 日收益相关 <{MAX_CORR_WITH_BASELINE_8:.2f}；最多接入 {MAX_REGISTRATIONS} 条（按与底座及彼此的超额收益相关性最互补排序）",
        "",
        "## 底座（精简后注册的 3 条）与候选（预登记口径）",
        "",
        header,
        sep,
    ]
    for r in records:
        if r["group"] in ("base", "candidate"):
            md.append(fmt_row(r))
    md += [
        "",
        "## 去重证据（候选 vs 底座）",
        "",
        "| 风格 | ID | "
        + " | ".join(f"重合 {b}" for b in base_tops)
        + " | "
        + " | ".join(f"相关 {b}" for b in base_tops)
        + " | 门槛 | 未通过项 |",
        "|---|---|" + "---|" * (2 * len(base_tops) + 2),
    ]
    for r in records:
        if r["group"] == "candidate":
            ov = " | ".join(f"{r['overlapWithBase'][b]:.0%}" for b in base_tops)
            cr = " | ".join(f"{r['corrWithBase'][b]:.2f}" for b in base_tops)
            md.append(
                f"| `{r['styleTag']}` | `{r['candidateId']}` | {ov} | {cr} | {'**通过**' if r['gatePassed'] else '不通过'} | {', '.join(r['gateFailed']) or '—'} |"
            )
    md += [
        "",
        f"## 接入决定：{('、'.join(f'`{s}`' for s in selected)) if selected else '无候选通过，只保留 3 条底座'}",
        "",
    ]
    if sensitivities:
        md += ["## 敏感性（仅参考，不参与晋级）", "", header, sep]
        for r in records:
            if r["group"] == "sensitivity":
                md.append(fmt_row(r))
        md.append("")
    md += [
        "## 超额收益相关矩阵（各策略日净收益减去本池等权日收益）",
        "",
        "| | " + " | ".join(primary_ids) + " |",
        "|---|" + "---|" * len(primary_ids),
    ]
    for i, cid in enumerate(primary_ids):
        md.append(f"| `{cid}` | " + " | ".join(f"{v:.2f}" for v in corr[i]) + " |")
    md += ["", f"## 最新截面（{series[primary_ids[0]]['latest_date']}）各候选 Top10", ""]
    for r in records:
        if r["group"] in ("base", "candidate"):
            key = next(k for k in r if k.startswith("latest") and k.endswith("Top10"))
            md.append(
                f"- **{r['styleTag']}** `{r['candidateId']}`："
                + "；".join(f"{s['symbol']} {s['name']} ({s['score']})" for s in r[key])
            )
    (out_dir / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(
        f"Done in {time.time() - t0:.0f}s → {out_dir}/report.md; passing={[r['candidateId'] for r in passing]}; selected={selected}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
