#!/usr/bin/env python3
"""Real-data parity: production ``_compute_raw_factor`` + production cross-sectional primitives vs the style-study
panel, for every close/volume-based recipe registered from the 2026-12-20 ten-style study.

Read-only. For one stored session ``D`` it rebuilds every eligible constituent's adjusted-close window exactly the way
``compute_daily_watch`` does (``adjust_close_pit`` anchored at ``D``, reindexed on the exchange calendar; for turnover
recipes also the production PIT share series via ``_resolve_shares_series_pit``), evaluates the production raw operator,
then runs the production MAD3 → Z-Score → industry+size neutralization and ranking, and compares the outcome with
``scripts/style_study_panel.py``'s panel path (the path that produced the backtest).

    .venv/bin/python -m scripts.style_study_parity [--session 2026-12-18] [--recipe csi500-high-250-v1 ...]

Exit status is non-zero when any recipe's Top-N order differs from the study panel.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from modules.recommendation.backend import recipes as recipe_registry
from modules.recommendation.backend.recipes import (
    CSI300_LOWVOL_V1,
    CSI500_LOW_SKEW_V1,
    RECIPES,
    DailyWatchRecipe,
)
from modules.recommendation.backend.watch_engine import (
    _compute_raw_factor,
    _extract_pit_factor_events_with_known,
    _mad_clip_1d,
    _neutralize_1d,
    _resolve_shares_series_pit,
    _window_day_cutoffs_ns,
    _zscore_1d,
    adjust_close_pit,
)
from scripts.style_study_panel import (
    MAD_K,
    MAD_SCALE,
    MARKET_ROOT,
    SHANGHAI,
    ZSCORE_DDOF,
    CandidateSpec,
    ReadOnlyMarketPanel,
    ns_to_sh_date,
    sh_close_ns,
)

# Study-side definitions of the registered styles (same ids/params as scripts/style_study.py). The study calls the
# CSI 300 float-turnover style ``csi300-low-turnover-flt-v1``; the registered recipe id is ``csi300-low-turnover-v1``.
STUDY_SPECS: dict[str, CandidateSpec] = {
    "lowvol-daily-v1": CandidateSpec(
        "lowvol-daily-v1",
        "低波",
        "000905.SH",
        "rolling_return_std",
        "asc",
        20,
        250,
        "#8",
        "",
        {"window": 250},
        "baseline",
    ),
    "csi300-lowvol-v1": CandidateSpec(
        "csi300-lowvol-v1",
        "低波",
        "000300.SH",
        "rolling_return_std",
        "asc",
        15,
        250,
        "S1",
        "",
        {"window": 250},
        "style",
    ),
    "csi300-low-turnover-v1": CandidateSpec(
        "csi300-low-turnover-flt-v1",
        "低换手",
        "000300.SH",
        "mean_turnover",
        "asc",
        15,
        20,
        "S3",
        "",
        {
            "window": 20,
            "min_periods": 10,
            "use_log": True,
            "shares_kind": "float",
            "split_adj_shares": True,
        },
        "style",
    ),
    "csi500-high-250-v1": CandidateSpec(
        "csi500-high-250-v1",
        "52周新高",
        "000905.SH",
        "high_proximity",
        "desc",
        20,
        250,
        "S7",
        "",
        {"lookback": 250},
        "style",
    ),
    "csi500-low-skew-v1": CandidateSpec(
        "csi500-low-skew-v1",
        "低偏度",
        "000905.SH",
        "return_skew",
        "asc",
        20,
        120,
        "S9",
        "",
        {"window": 120},
        "style",
    ),
}
TURNOVER_KINDS = frozenset({"mean_turnover", "lowvol_lowturn_composite"})
# Registered recipes come from the registry; the two defensive duplicates taken out of the registry on 2026-12-20
# stay checkable through their constants.
RECIPE_SOURCES: dict[str, DailyWatchRecipe] = {
    **{rid: recipe_registry.get_recipe(rid) for rid in RECIPES},
    CSI300_LOWVOL_V1.recipe_id: CSI300_LOWVOL_V1,
    CSI500_LOW_SKEW_V1.recipe_id: CSI500_LOW_SKEW_V1,
}
REGISTERED_IDS = list(RECIPES)


def _iso_sh(ns: int) -> str:
    return pd.Timestamp(int(ns), tz="UTC").tz_convert(SHANGHAI).isoformat()


def _shares_rows(iid: str) -> list[dict[str, Any]]:
    """Stored Baostock share records converted to the wire shape the production parser expects."""
    path = MARKET_ROOT / "research" / "shares" / f"{iid}.json"
    if not path.exists():
        return []
    rows = []
    for r in json.loads(path.read_text(encoding="utf-8")).get("rows") or []:
        if (
            r.get("kind") not in {"outstanding", "float"}
            or r.get("date") is None
            or r.get("knownAt") is None
        ):
            continue
        rows.append(
            {
                "date": ns_to_sh_date(int(r["date"])),
                "shares": r["shares"],
                "kind": r["kind"],
                "knownAt": _iso_sh(int(r["knownAt"])),
            }
        )
    return rows


def _production_cross_section(
    panel: ReadOnlyMarketPanel, recipe: DailyWatchRecipe, ti: int
) -> dict[str, Any]:
    day_iso = panel.dates[ti]
    cutoff_ns = sh_close_ns(day_iso)
    # The provider keeps max(warmup+1, new-listing window) sessions; mirror that (plus nothing else) so the
    # production operators see the same trailing window they see on a live day.
    n_sessions = max(
        recipe.warmup_bars + 1, recipe.new_listing_days if recipe.leave_out_new_listings else 0
    )
    window_dates = panel.dates[ti - (n_sessions - 1) : ti + 1]
    calendar_sessions = tuple(
        {"date": d, "close": f"{d}T15:00:00+08:00"} for d in panel.dates[: ti + 1]
    )
    day_cutoffs_ns = _window_day_cutoffs_ns(
        calendar_sessions,
        window_dates,
        session_date_iso=day_iso,
        cutoff_ns=cutoff_ns,
        timezone=recipe.timezone,
    )
    needs_turnover = recipe.factor_kind in TURNOVER_KINDS
    elig = panel.eligibility_mask(ti, recipe.warmup_bars)
    raw_values: dict[str, float] = {}
    industry: dict[str, str] = {}
    log_size: dict[str, float] = {}
    for col in np.flatnonzero(elig):
        iid = panel.iids[col]
        col_close = panel.raw_close[: ti + 1, col]
        mask = np.isfinite(col_close) & (col_close > 0)
        f_idx = np.flatnonzero(mask)[-n_sessions:]
        if f_idx[-1] != ti or len(f_idx) < recipe.warmup_bars // 2 + 1:
            continue
        f_dates = [panel.dates[k] for k in f_idx]
        f_raw = col_close[f_idx]
        factor_rows = [
            {
                "exDate": ev["exDate"],
                "splitFactor": ev["splitFactor"],
                "dividendFactor": ev["dividendFactor"],
                "knownAt": ev["knownAt"],
            }
            for ev in panel._factor_events_by_iid[iid]
        ]
        adj = adjust_close_pit(
            f_dates,
            f_raw,
            factor_rows,
            session_date_iso=day_iso,
            cutoff_ns=cutoff_ns,
            adjustment=recipe.adjustment,
        )
        close_series = pd.Series(adj, index=f_dates, dtype=np.float64).reindex(window_dates)
        volume_series: pd.Series | None = None
        shares_series: pd.Series | None = None
        if needs_turnover:
            f_volumes = panel.raw_volume[f_idx, col].astype(np.float64)
            volume_series = pd.Series(f_volumes, index=f_dates, dtype=np.float64).reindex(
                window_dates
            )
            split_events = (
                _extract_pit_factor_events_with_known(
                    factor_rows, session_date_iso=day_iso, cutoff_ns=cutoff_ns
                )
                if recipe.split_adjust_shares and factor_rows
                else []
            )
            shares_series = _resolve_shares_series_pit(
                _shares_rows(iid),
                window_dates=window_dates,
                day_cutoffs_ns=day_cutoffs_ns,
                cutoff_ns=cutoff_ns,
                kind=recipe.shares_kind,
                timezone=recipe.timezone,
                split_adjust=recipe.split_adjust_shares,
                split_events=split_events,
            )
        value = _compute_raw_factor(
            close_series, recipe, aligned_volume=volume_series, aligned_shares=shares_series
        )
        if not math.isfinite(value):
            continue
        raw_values[iid] = value
        industry[iid] = panel.industry_names[int(panel.industry_id[ti, col])]
        log_size[iid] = float(panel.log_size[ti, col])
    iids = sorted(raw_values, key=lambda i: (panel.symbols[panel.iid_to_col[i]], i))
    x = np.asarray([raw_values[i] for i in iids], dtype=np.float64)
    x = _zscore_1d(_mad_clip_1d(x, mad_scale=MAD_SCALE, k=MAD_K), ddof=ZSCORE_DDOF)
    if recipe.neutralize == "industry+size":
        x = _neutralize_1d(
            x,
            [industry[i] for i in iids],
            np.asarray([log_size[i] for i in iids], dtype=np.float64),
        )
    else:
        x = _neutralize_1d(x, [industry[i] for i in iids], None)
    sign = 1.0 if recipe.rank_direction == "asc" else -1.0
    order = sorted(
        range(len(iids)),
        key=lambda k: (sign * float(x[k]), panel.symbols[panel.iid_to_col[iids[k]]], iids[k]),
    )
    top = [iids[k] for k in order[: recipe.top_n]]
    return {
        "day": day_iso,
        "raw": raw_values,
        "scores": dict(zip(iids, (float(v) for v in x), strict=True)),
        "top": top,
    }


def compare_recipe(recipe_id: str, panel: ReadOnlyMarketPanel, ti: int) -> dict[str, Any]:
    recipe = RECIPE_SOURCES[recipe_id]
    spec = STUDY_SPECS[recipe_id]
    assert recipe.factor_kind == spec.factor_kind and recipe.lookback_window == spec.warmup_bars, (
        recipe_id
    )
    assert recipe.rank_direction == spec.rank_direction and recipe.top_n == spec.top_n, recipe_id
    prod = _production_cross_section(panel, recipe, ti)
    scores, top_cols = panel.compute_scores_on_dates(spec, [ti])[ti]
    study_top = [panel.iids[c] for c in top_cols]
    study_scores = {panel.iids[c]: float(scores[c]) for c in np.flatnonzero(np.isfinite(scores))}
    common = sorted(set(prod["scores"]) & set(study_scores))
    score_diffs = [abs(prod["scores"][i] - study_scores[i]) for i in common]
    study_raw = panel._compute_raw_panel(spec)[ti]
    raw_diffs = [
        abs(prod["raw"][i] - float(study_raw[panel.iid_to_col[i]]))
        for i in prod["raw"]
        if np.isfinite(study_raw[panel.iid_to_col[i]])
    ]
    return {
        "recipeId": recipe_id,
        "registered": recipe_id in REGISTERED_IDS,
        "factorKind": recipe.factor_kind,
        "sessionDate": prod["day"],
        "productionRanked": len(prod["scores"]),
        "studyRanked": len(study_scores),
        "commonRanked": len(common),
        "topNExactOrderMatch": prod["top"] == study_top,
        "topNSetOverlap": len(set(prod["top"]) & set(study_top)),
        "maxScoreDiff": max(score_diffs) if score_diffs else float("nan"),
        "maxRawValueDiff": max(raw_diffs) if raw_diffs else float("nan"),
        "productionTopN": [
            {
                "rank": r + 1,
                "symbol": panel.symbols[panel.iid_to_col[i]],
                "name": panel.names[panel.iid_to_col[i]],
                "rawValue": prod["raw"][i],
                "score": round(prod["scores"][i], 4),
            }
            for r, i in enumerate(prod["top"])
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--session", default=None, help="session date (default: last stored session)"
    )
    parser.add_argument(
        "--recipe",
        action="append",
        choices=sorted(STUDY_SPECS),
        default=None,
        help="recipe to check (default: every registered recipe; de-registered constants allowed explicitly)",
    )
    parser.add_argument("--json", default=None, help="write results JSON here")
    args = parser.parse_args()
    recipe_ids = args.recipe or REGISTERED_IDS

    panels: dict[str, ReadOnlyMarketPanel] = {}
    results: list[dict[str, Any]] = []
    for recipe_id in recipe_ids:
        pool = STUDY_SPECS[recipe_id].index_symbol
        if pool not in panels:
            panels[pool] = ReadOnlyMarketPanel(pool, panel_start="2017-06-01")
        panel = panels[pool]
        session = args.session or panel.dates[-1]
        ti = panel.date_to_idx[session]
        res = compare_recipe(recipe_id, panel, ti)
        results.append(res)
        tag = "" if res["registered"] else " (unregistered)"
        print(
            f"{recipe_id:24s}{tag} {session} ranked={res['productionRanked']}/{res['studyRanked']} "
            f"TopN exact order={res['topNExactOrderMatch']} overlap={res['topNSetOverlap']} "
            f"maxScoreDiff={res['maxScoreDiff']:.2e} maxRawDiff={res['maxRawValueDiff']:.2e}"
        )
        for row in res["productionTopN"][:5]:
            print(
                f"    {row['rank']:>2}. {row['symbol']} {row['name']} raw={row['rawValue']:.4f} score={row['score']}"
            )
    if args.json:
        Path(args.json).write_text(
            json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    ok = all(r["topNExactOrderMatch"] for r in results)
    print("PARITY", "OK" if ok else "MISMATCH")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
