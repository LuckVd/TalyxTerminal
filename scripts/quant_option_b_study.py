#!/usr/bin/env python3
"""QAC-1228 Stage 2: pre-registered pure out-of-sample Option B study.

Two tracks, executed strictly per ``docs/quant-option-b-preregistration.md``:

* Track 1 (``P1``-``P6``): low-correlation base portfolio weighting with both
  a causal leg-return layer (Layer A) and the real stock-level aggregated
  ``ClockEngine`` layer (Layer B, 3M CNY main + 1M CNY sensitivity).
* Track 2 (``M1``-``M5``): low-turnover, slow-factor stock selection on CSI 800
  with real A-share matching, Ridge(alpha=300) control, 12-window rolling
  Walk-Forward and Top-N uniqueness diagnostics.
* G07 perturbation bit-exact check + full-chain/truncation lookahead checks.

Usage (from repository root)::

    .venv/bin/python -m scripts.quant_option_b_study --phase all
    .venv/bin/python -m scripts.quant_option_b_study --phase legs
    .venv/bin/python -m scripts.quant_option_b_study --phase track1
    .venv/bin/python -m scripts.quant_option_b_study --phase track2
    .venv/bin/python -m scripts.quant_option_b_study --phase wf
    .venv/bin/python -m scripts.quant_option_b_study --phase g07
    .venv/bin/python -m scripts.quant_option_b_study --phase assemble

Read-only local Market data only; never pushes git or touches services.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.quant.native.signal_engine import (  # noqa: E402
    SignalPanel,
    check_signal_lookahead,
    generate_multi_factor,
    generate_tabular_ml,
)
from modules.quant.native.strategy_engine.clock import ClockEngine  # noqa: E402
from modules.quant.native.strategy_engine.sweep import run_walk_forward  # noqa: E402
from modules.quant.native.strategy_engine.types import EngineConfig  # noqa: E402
from scripts import quant_multifactor_lib as LIB  # noqa: E402
from scripts import quant_multifactor_study as MS  # noqa: E402
from scripts import quant_option_b_lib as OBLIB  # noqa: E402
from scripts.quant_multifactor_lib import _perturb_panel_after  # noqa: E402
from scripts.quant_multifactor_study import (  # noqa: E402
    NS_PER_MS,
    OOS_END,
    OOS_START,
    MarketLoader,
    _cache_dir,
)

OUT_DEFAULT = ROOT / "output" / "quant-option-b-study-20261223"
PHASES = ("all", "legs", "track1", "track2", "wf", "g07", "assemble")
LEG_NAMES = ("#8", "S3", "S7", "A4")
LEG_CONFIG = {
    "#8": {"kind": "lowvol", "pool": "500", "top_n": 20, "buffer": 30, "rebalance_every": 10},
    "S3": {"kind": "turnover", "pool": "300", "top_n": 20, "buffer": 30, "rebalance_every": 10},
    "S7": {"kind": "high", "pool": "500", "top_n": 20, "buffer": 30, "rebalance_every": 10},
    "A4": {"kind": "a4", "pool": "300", "top_n": 15, "buffer": 20, "rebalance_every": 20},
}
TRACK1_SCHEMES = ("P1", "P2", "P3", "P4", "P5", "P6")
TRACK2_NAMES = ("M1", "M2", "M3", "M4", "M5")
TRACK2_TITLES = {
    "M1": "LT-CSI800-SlowICIR-20d",
    "M2": "LT-CSI800-ElasticNet-20d",
    "M3": "LT-CSI800-LGBMEns-20d",
    "M4": "LT-CSI800-LGBMEns-40d",
    "M5": "LT-CSI800-LGBMEns-Sticky20d",
}
TRACK2_STRATEGY = {
    "M1": {"top_n": 20, "buffer": 60, "rebalance_every": 20, "sticky_sigma": 0.0},
    "M2": {"top_n": 20, "buffer": 60, "rebalance_every": 20, "sticky_sigma": 0.0},
    "M3": {"top_n": 20, "buffer": 60, "rebalance_every": 20, "sticky_sigma": 0.0},
    "M4": {"top_n": 20, "buffer": 60, "rebalance_every": 40, "sticky_sigma": 0.0},
    "M5": {"top_n": 20, "buffer": 40, "rebalance_every": 20, "sticky_sigma": 0.35},
}
LIGHTGBM_HP = {
    "num_leaves": 23, "max_depth": 5, "min_child_samples": 120, "reg_lambda": 15.0,
    "reg_alpha": 1.0, "colsample_bytree": 0.75, "subsample": 0.8, "learning_rate": 0.025,
    "n_estimators": 150, "early_stopping_rounds": 20, "n_jobs": 4,
}
WORST_BASE_SHARPE_FLOOR = 0.629  # fixed preregistered reference only
OOS_YEARS = ("2021", "2022", "2023", "2024", "2025", "2026")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        return float(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    raise TypeError(type(obj))


def _dump_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8")


def _strip_metrics(m: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in m.items() if k not in ("dailyReturns", "dailyEw", "dailyIdx", "monthlyHoldings")}


def _fixed_slot_pick(ranked_syms: list[str], held: set[str], top_n: int, buffer: int) -> list[str]:
    return OBLIB._fixed_slots(ranked_syms, held, top_n, buffer)


# ── market / panel context ────────────────────────────────────────────────────────────────────

class _Context:
    def __init__(self, out_dir: Path, use_cache: bool = True):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.cache = _cache_dir(self.out_dir)
        self.use_cache = bool(use_cache)
        self.loader = MarketLoader()
        self.oos_start_idx = next(i for i, d in enumerate(self.loader.index_days) if d >= OOS_START)
        self.wf_start_idx = next(i for i, d in enumerate(self.loader.index_days) if d >= "2019-01-02")
        self._data_all: dict[str, Any] | None = None
        self._panels: dict[str, Any] | None = None

    def data_all(self) -> dict[str, Any]:
        if self._data_all is not None:
            return self._data_all
        path = self.cache / "market.pkl"
        data = MS._load_pickle(path) if self.use_cache else None
        if data is None:
            print("[study] loading full local CN market snapshot (read-only) ...", flush=True)
            u_all = self.loader.load_universe("ALL.SH")
            data = self.loader.load_iids(u_all["iids"], with_financials=True)
            if self.use_cache:
                MS._save_pickle(path, data)
        else:
            print("[cache] reused full local market snapshot", flush=True)
        self._data_all = data
        return data

    def pan(self) -> dict[str, Any]:
        if self._panels is not None:
            return self._panels
        loader = self.loader
        data = self.data_all()
        u_800 = loader.load_universe("000906.SH")
        u_500 = loader.load_universe("000905.SH")
        u_300 = loader.load_universe("000300.SH")
        member_800 = loader.member_mask(data, u_800["intervals"])
        member_500 = loader.member_mask(data, u_500["intervals"])
        member_300 = loader.member_mask(data, u_300["intervals"])
        iid_to_col = {iid: j for j, iid in enumerate(data["iids"])}
        cols_800 = sorted(iid_to_col[iid] for iid in u_800["iids"] if iid in iid_to_col)
        cols_300 = sorted(iid_to_col[iid] for iid in u_300["iids"] if iid in iid_to_col)
        panel_800 = MS.build_signal_panel(loader, data, cols_800, member_800, with_financials=True, with_shares=True)
        panel_300 = MS.build_signal_panel(loader, data, cols_300, member_300, with_financials=False, with_shares=True)
        mem500_cols = member_500[:, cols_800]
        mem300_cols = member_300[:, cols_800]
        pool_base_800 = panel_800.filter_mask(filter_halted=True, new_listing_days=60, illiquid_percentile=0.0)[0]
        elig_500 = pool_base_800 & mem500_cols
        elig_300 = pool_base_800 & mem300_cols
        self._panels = {
            "data": data, "cols_800": cols_800, "cols_300": cols_300,
            "panel_800": panel_800, "panel_300": panel_300,
            "member_800": member_800, "member_500": member_500, "member_300": member_300,
            "mem500_cols": mem500_cols, "mem300_cols": mem300_cols,
            "pool_base_800": pool_base_800, "elig_500": elig_500, "elig_300": elig_300,
        }
        return self._panels

    def benches(self) -> dict[str, Any]:
        p = self.pan()
        data = p["data"]
        ew_800, idx_906 = MS.benchmark_daily_returns(
            self.loader, data, p["panel_800"], p["pool_base_800"], "000906.SH")
        ew_500, _ = MS.benchmark_daily_returns(
            self.loader, data, p["panel_800"], p["elig_500"], "000906.SH")
        ew_300, _ = MS.benchmark_daily_returns(
            self.loader, data, p["panel_800"], p["elig_300"], "000906.SH")
        return {
            "ew_800": ew_800, "idx_906": idx_906,
            "ew_500": ew_500, "ew_300": ew_300,
            "idx_905": MS.index_daily_series(self.loader, "000905.SH"),
            "idx_300": MS.index_daily_series(self.loader, "000300.SH"),
        }

    def md_800(self) -> tuple[Any, EngineConfig, list[Any], dict[int, str]]:
        p = self.pan()
        return MS.build_md_for_panel(self.loader, p["data"], p["cols_800"], p["panel_800"])


# ── Track 1 signals ───────────────────────────────────────────────────────────────────────────

def compute_track1_signals(panel: SignalPanel, elig_500: np.ndarray, elig_300: np.ndarray,
                           shares: np.ndarray | None, shares_flt: np.ndarray | None = None) -> dict[str, np.ndarray]:
    """Causal leg signals on the combined CSI 800 panel (#8, S3, S7, A4)."""
    shares_use = shares if shares is not None else np.full(panel.shape, np.nan)
    flt_use = shares_flt if shares_flt is not None else shares_use
    s8 = MS.baseline_score(panel, "lowvol", elig_500, shares_use)
    s3 = MS.baseline_score(panel, "turnover", elig_300, flt_use)
    s7 = MS.baseline_score(panel, "high", elig_500, shares_use)
    a4 = OBLIB.compute_a4_frog_pan_score(panel, member=elig_300).to_numpy(dtype=np.float64)
    out = {}
    for name, arr, elig in (("#8", s8, elig_500), ("S3", s3, elig_300), ("S7", s7, elig_500), ("A4", a4, elig_300)):
        vals = np.asarray(arr, dtype=np.float64).copy()
        vals[~(elig & np.isfinite(vals))] = np.nan
        out[name] = vals
    return out


def _daily_targets(signal: np.ndarray, days: list[str], oos_start_idx: int,
                   top_n: int, buffer: int, rebalance_every: int) -> dict[str, list[str]]:
    ranked_cache: dict[int, list[str]] = {}
    chosen: list[str] = []
    last: int | None = None
    out: dict[str, list[str]] = {}
    for t in range(oos_start_idx, signal.shape[0]):
        row = signal[t]
        finite = np.isfinite(row)
        if last is None or (t - last) >= rebalance_every:
            order = np.flatnonzero(finite)
            if len(order):
                order = order[np.lexsort((order, -row[order]))]
                ranked_cache = [str(order[i]) for i in range(len(order))]
                # map indices to symbol columns is done by caller? use integer keys here
                chosen = _fixed_slot_pick(ranked_cache, set(chosen), top_n, buffer)
                last = t
        out[days[t]] = sorted(chosen)
    return out


# ── Track 2 signals ───────────────────────────────────────────────────────────────────────────

def _target_rank20(panel: SignalPanel, eligible: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    fwd, decisions, settlement = panel.forward_returns(
        holding=20, delay=1, return_clock="next_open_to_next_open")
    target = MS._rank_zscore_target(fwd, eligible)
    return target, decisions, settlement


def _n1_features(panel: SignalPanel, factors: dict[str, np.ndarray], eligible: np.ndarray) -> dict[str, np.ndarray]:
    raw_close = panel.fields["raw_close"]
    shares = panel.shares if panel.shares is not None else np.full(panel.shape, np.nan)
    with np.errstate(invalid="ignore"):
        cap = np.where((raw_close > 0.0) & (shares > 0.0), raw_close * shares, np.nan)
    cap_df = pd.DataFrame(cap, index=panel.dates, columns=panel.columns)
    out: dict[str, np.ndarray] = {}
    for name, raw in factors.items():
        frame = raw if isinstance(raw, pd.DataFrame) else pd.DataFrame(
            np.asarray(raw, dtype=np.float64), index=panel.dates, columns=panel.columns)
        out[name] = LIB.apply_neutralization(
            frame, "N1", industry=panel.industry, size=cap_df, member=eligible,
        ).to_numpy(dtype=np.float64)
    return out


def compute_track2_signal(panel: SignalPanel, key: str) -> np.ndarray:
    """Deterministic full-chain signal for M1..M5 (also used by lookahead checks)."""
    key = str(key).strip().upper()
    if key in ("M4", "M5"):
        key = "M3"
    if key not in ("M1", "M2", "M3"):
        raise ValueError(f"Unknown track2 signal {key!r}")
    slow = OBLIB.compute_slow_v2_factors(panel)
    factors = slow["factors"]
    hard = slow["hardFilter"]
    base = panel.filter_mask(filter_halted=True, new_listing_days=60, illiquid_percentile=0.0)[0]
    eligible = base & np.asarray(hard["keep"], dtype=bool)
    if key == "M1":
        raw_close = panel.fields["raw_close"]
        shares = panel.shares if panel.shares is not None else np.full(panel.shape, np.nan)
        with np.errstate(invalid="ignore"):
            cap = np.where((raw_close > 0.0) & (shares > 0.0), raw_close * shares, np.nan)
        cap_df = pd.DataFrame(cap, index=panel.dates, columns=panel.columns)
        strength = factors["S_IND_MOM_SLOW"]
        upstream = {}
        for name, raw in factors.items():
            frame = raw if isinstance(raw, pd.DataFrame) else pd.DataFrame(
                np.asarray(raw, dtype=np.float64), index=panel.dates, columns=panel.columns)
            upstream[name] = LIB.apply_neutralization(
                frame, "N2", industry=panel.industry, size=cap_df,
                industry_strength=strength, tilt_weight=0.25, member=eligible,
            ).to_numpy(dtype=np.float64)
        fwd, decisions, settlement = panel.forward_returns(
            holding=20, delay=1, return_clock="next_open_to_next_open")
        gen = generate_multi_factor(
            panel, upstream, fwd, eligible,
            delay=1, holding=20, return_clock="next_open_to_next_open",
            settlement_times=settlement, weighting="rolling_icir", window=240,
            min_valid_days=60, negative_ic="clip_zero", min_coverage=0.5,
            pre_extremes="none", pre_scale="none", pre_neutralize="none", post_scale="none",
        )
        arr = np.asarray(gen["signal"], dtype=np.float64)
        arr[~eligible] = np.nan
        return arr
    target, decisions, settlement = _target_rank20(panel, eligible)
    features = _n1_features(panel, factors, eligible)
    if key == "M2":
        gen = generate_tabular_ml(
            panel, target, decisions, settlement, eligible,
            algorithm="elasticnet", feature_set="none", library_features=features,
            train_bars=500, val_bars=0, test_bars=60, expanding=False,
            hyperparams={"alpha": 0.05, "l1_ratio": 0.5, "max_iter": 2000}, seed=42,
        )
        arr = np.asarray(gen["signal"], dtype=np.float64)
        arr[~eligible] = np.nan
        return arr
    signals = []
    for seed in (42, 102, 202):
        gen = generate_tabular_ml(
            panel, target, decisions, settlement, eligible,
            algorithm="lightgbm", feature_set="none", library_features=features,
            train_bars=500, val_bars=60, test_bars=60, expanding=False,
            hyperparams=LIGHTGBM_HP, seed=seed,
        )
        signals.append(np.asarray(gen["signal"], dtype=np.float64))
    stack = np.stack(signals, axis=0)
    count = np.isfinite(stack).sum(axis=0)
    total = np.where(np.isfinite(stack), stack, 0.0).sum(axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        arr = np.where(count > 0, total / np.maximum(count, 1), np.nan)
    arr[~eligible] = np.nan
    return arr


def _track2_bundle(ctx: _Context, use_cache: bool = True) -> dict[str, Any]:
    cache_path = ctx.cache / "track2_signals.pkl"
    cached = MS._load_pickle(cache_path) if use_cache else None
    if cached is not None:
        print("[cache] reused track2 signals", flush=True)
        return cached
    p = ctx.pan()
    panel = p["panel_800"]
    t0 = time.time()
    slow = OBLIB.compute_slow_v2_factors(panel)
    factors = slow["factors"]
    hard = slow["hardFilter"]
    eligible = p["pool_base_800"] & np.asarray(hard["keep"], dtype=bool)
    print(f"[study] SLOW_V2 factors + HARD_FILTER computed in {time.time() - t0:.1f}s", flush=True)
    raw_close = panel.fields["raw_close"]
    shares = panel.shares if panel.shares is not None else np.full(panel.shape, np.nan)
    with np.errstate(invalid="ignore"):
        cap = np.where((raw_close > 0.0) & (shares > 0.0), raw_close * shares, np.nan)
    cap_df = pd.DataFrame(cap, index=panel.dates, columns=panel.columns)
    strength = factors["S_IND_MOM_SLOW"]
    upstream = {}
    for name, raw in factors.items():
        upstream[name] = LIB.apply_neutralization(
            raw if isinstance(raw, pd.DataFrame) else pd.DataFrame(
                np.asarray(raw, dtype=np.float64), index=panel.dates, columns=panel.columns),
            "N2", industry=panel.industry, size=cap_df,
            industry_strength=strength, tilt_weight=0.25, member=eligible,
        ).to_numpy(dtype=np.float64)
    target, decisions, settlement = _target_rank20(panel, eligible)
    features_n1 = _n1_features(panel, factors, eligible)

    t0 = time.time()
    fwd20, dec20, stl20 = panel.forward_returns(holding=20, delay=1, return_clock="next_open_to_next_open")
    m1_gen = generate_multi_factor(
        panel, upstream, fwd20, eligible,
        delay=1, holding=20, return_clock="next_open_to_next_open", settlement_times=stl20,
        weighting="rolling_icir", window=240, min_valid_days=60, negative_ic="clip_zero",
        min_coverage=0.5, pre_extremes="none", pre_scale="none", pre_neutralize="none",
        post_scale="none",
    )
    m1 = np.asarray(m1_gen["signal"], dtype=np.float64)
    m1[~eligible] = np.nan
    print(f"[study] M1 signal in {time.time() - t0:.1f}s", flush=True)

    t0 = time.time()
    m2_gen = generate_tabular_ml(
        panel, target, decisions, settlement, eligible, algorithm="elasticnet",
        feature_set="none", library_features=features_n1, train_bars=500, val_bars=0,
        test_bars=60, expanding=False,
        hyperparams={"alpha": 0.05, "l1_ratio": 0.5, "max_iter": 2000}, seed=42,
    )
    m2 = np.asarray(m2_gen["signal"], dtype=np.float64)
    m2[~eligible] = np.nan
    print(f"[study] M2 signal in {time.time() - t0:.1f}s", flush=True)

    t0 = time.time()
    seed_gens = []
    seed_signals = []
    for seed in (42, 102, 202):
        gen = generate_tabular_ml(
            panel, target, decisions, settlement, eligible, algorithm="lightgbm",
            feature_set="none", library_features=features_n1, train_bars=500, val_bars=60,
            test_bars=60, expanding=False, hyperparams=LIGHTGBM_HP, seed=seed,
        )
        seed_gens.append(gen)
        seed_signals.append(np.asarray(gen["signal"], dtype=np.float64))
        print(f"[study] M3 seed={seed} signal in {time.time() - t0:.1f}s", flush=True)
    stack = np.stack(seed_signals, axis=0)
    count = np.isfinite(stack).sum(axis=0)
    total = np.where(np.isfinite(stack), stack, 0.0).sum(axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        m3 = np.where(count > 0, total / np.maximum(count, 1), np.nan)
    m3[~eligible] = np.nan

    t0 = time.time()
    ridge_gen = generate_tabular_ml(
        panel, target, decisions, settlement, eligible, algorithm="ridge",
        feature_set="none", library_features=features_n1, train_bars=500, val_bars=60,
        test_bars=60, expanding=False, hyperparams={"alpha": 300.0}, seed=42,
    )
    ridge = np.asarray(ridge_gen["signal"], dtype=np.float64)
    ridge[~eligible] = np.nan
    print(f"[study] Ridge(alpha=300) signal in {time.time() - t0:.1f}s", flush=True)

    imp_map: dict[str, float] = {}
    for gen in seed_gens:
        for item in gen.get("featureImportance") or []:
            imp_map[item["feature"]] = imp_map.get(item["feature"], 0.0) + float(item["importance"]) / len(seed_gens)
    payload = {
        "signals": {"M1": m1, "M2": m2, "M3": m3, "M4": m3, "M5": m3, "RIDGE300": ridge},
        "eligible": eligible,
        "hardFilter": hard,
        "slowFactorDiagnostics": {
            name: {
                "finiteCells": int(np.isfinite(np.asarray(df)).sum()),
                "nonNanDates": int(np.isfinite(np.asarray(df)).any(axis=1).sum()),
            }
            for name, df in factors.items()
        },
        "hardFilterCoverage": hard.get("coverage"),
        "signalDiagnostics": {
            "M1": {
                "factorNames": m1_gen.get("factorNames"),
                "correlationMatrix": m1_gen.get("correlationMatrix"),
                "weightsLast": np.asarray(m1_gen["weights"][-1], dtype=float).tolist(),
                "preRegisteredNote": "rolling_icir window=240 min_valid=60 clip_zero; N2 size-neutral + 0.25 S_IND_MOM_SLOW tilt",
            },
            "M2": {
                "featureImportance": m2_gen.get("featureImportance"),
                "windows": len(m2_gen.get("windows") or []),
                "algorithm": "elasticnet", "alpha": 0.05, "l1_ratio": 0.5,
            },
            "M3": {
                "featureImportance": sorted(
                    [{"feature": k, "importance": v} for k, v in imp_map.items()],
                    key=lambda r: -r["importance"]),
                "seeds": [42, 102, 202],
                "windows": [len(g.get("windows") or []) for g in seed_gens],
                "hyperparams": dict(LIGHTGBM_HP),
            },
            "RIDGE300": {
                "featureImportance": ridge_gen.get("featureImportance"),
                "windows": len(ridge_gen.get("windows") or []),
                "algorithm": "ridge", "alpha": 300.0,
            },
        },
        "mlWindowCounts": {"M2": len(m2_gen.get("windows") or []),
                           "M3": [len(g.get("windows") or []) for g in seed_gens],
                           "RIDGE300": len(ridge_gen.get("windows") or [])},
    }
    if use_cache:
        MS._save_pickle(cache_path, payload)
    return payload


# ── metrics helpers ───────────────────────────────────────────────────────────────────────────

def _series_metrics(days: list[str], rets: np.ndarray, ew_series: pd.Series,
                    idx_series: pd.Series, *, turnover: float | None = None,
                    costs_total: float | None = None) -> dict[str, Any]:
    base = MS.perf_metrics(rets, risk_free=0.0)
    ew = ew_series.reindex(days).fillna(0.0).to_numpy(dtype=np.float64)
    idx = idx_series.reindex(days).fillna(0.0).to_numpy(dtype=np.float64)
    ew_m = MS.perf_metrics(ew, risk_free=0.0)
    idx_m = MS.perf_metrics(idx, risk_free=0.0)
    out = {
        **base, "grossCagr": base["cagr"],
        "excessEw": float(base["cagr"] - ew_m["cagr"]),
        "excessIdx": float(base["cagr"] - idx_m["cagr"]),
        "ewCagr": float(ew_m["cagr"]), "idxCagr": float(idx_m["cagr"]),
        "turnover": None if turnover is None else float(turnover),
        "costsTotal": None if costs_total is None else float(costs_total),
        "bankrupt": False, "avgHoldings": None,
    }
    years_out: dict[str, Any] = {}
    for year in OOS_YEARS:
        mask = np.array([d.startswith(year) for d in days])
        if not mask.any():
            continue
        r_y, ew_y, idx_y = rets[mask], ew[mask], idx[mask]
        sr = float(np.prod(1.0 + r_y) - 1.0)
        er = float(np.prod(1.0 + ew_y) - 1.0)
        ir = float(np.prod(1.0 + idx_y) - 1.0)
        years_out[year] = {
            "strategyNet": sr, "poolEw": er, "index": ir,
            "excessEw": sr - er, "excessIdx": sr - ir,
            "maxDrawdown": MS._max_drawdown(r_y),
        }
    out["yearly"] = years_out
    out["yearsBeatEw"] = sum(1 for v in years_out.values() if v["excessEw"] > 0)
    out["yearsBeatIdx"] = sum(1 for v in years_out.values() if v["excessIdx"] > 0)
    out["yearsBeatBoth"] = sum(1 for v in years_out.values() if v["excessEw"] > 0 and v["excessIdx"] > 0)
    out["dailyReturns"] = {d: float(r) for d, r in zip(days, rets, strict=True)}
    out["dailyEw"] = {d: float(r) for d, r in zip(days, ew, strict=True)}
    out["dailyIdx"] = {d: float(r) for d, r in zip(days, idx, strict=True)}
    return out


def _by_day_series(metrics_or_dict: dict[str, Any], key: str = "dailyReturns") -> pd.Series:
    return pd.Series(metrics_or_dict.get(key) or {}, dtype=np.float64).sort_index()


def _leg_oos_returns(legs_payload: dict[str, Any]) -> pd.DataFrame:
    series = {}
    for name in LEG_NAMES:
        s = pd.Series(legs_payload["metrics"][name].get("dailyReturns") or {}, dtype=np.float64)
        s.index = pd.DatetimeIndex(pd.to_datetime(s.index, utc=True))
        series[name] = s.sort_index()
    df = pd.DataFrame(series).sort_index()
    return df.dropna(how="all")


# ── Phase: legs ───────────────────────────────────────────────────────────────────────────────

def run_legs(ctx: _Context, use_cache: bool = True) -> dict[str, Any]:
    cache_path = ctx.cache / "legs.pkl"
    cached = MS._load_pickle(cache_path) if use_cache else None
    if cached is not None:
        print("[cache] reused legs phase", flush=True)
        return cached
    p = ctx.pan()
    loader = ctx.loader
    panel = p["panel_800"]
    t0 = time.time()
    signals = compute_track1_signals(panel, p["elig_500"], p["elig_300"], panel.shares, p["data"]["shares_flt"][:, p["cols_800"]])
    print(f"[study] track1 leg signals computed in {time.time() - t0:.1f}s", flush=True)
    benches = ctx.benches()
    md, cfg, specs, openmap = ctx.md_800()
    close_ns = loader.close_times_ms.astype(np.int64) * NS_PER_MS
    symbols = [sp.symbol for sp in specs]
    days_all = loader.index_days

    metrics: dict[str, Any] = {}
    hist_returns: dict[str, dict[str, float]] = {}
    daily_targets: dict[str, dict[str, list[str]]] = {}
    for name in LEG_NAMES:
        lc = LEG_CONFIG[name]
        sig = signals[name]
        pad = {"signal": sig}
        MS.attach_signals(md, close_ns, pad)
        run_cfg = copy.copy(cfg)
        run_cfg.initial_capital = 1_000_000.0
        run_cfg.trade_from_bar = ctx.oos_start_idx
        strat = MS.BufferedSignalStrategy(
            top_n=lc["top_n"], buffer=lc["buffer"], rebalance_every=lc["rebalance_every"], invest=0.95)
        res = ClockEngine(md, strat, run_cfg).run()
        if name in ("#8", "S7"):
            ew_bench, idx_bench = benches["ew_500"], benches["idx_905"]
            bench_label = "中证500 / 000905.SH"
        elif name == "S3":
            ew_bench, idx_bench = benches["ew_300"], benches["idx_300"]
            bench_label = "沪深300 / 000300.SH"
        else:
            ew_bench, idx_bench = benches["ew_300"], benches["idx_300"]
            bench_label = "沪深300 / 000300.SH"
        m = MS.evaluate_result(loader, res, openmap, ew_bench, idx_bench, symbols)
        m["benchmark"] = bench_label
        metrics[name] = m
        print(
            f"[study] leg {name}: cagr={m['cagr']:.4f} sharpe={m['sharpe0']:.3f} "
            f"mdd={m['maxDrawdown']:.3f} turnover={m['turnover']:.2f}", flush=True)

        # Daily target selection table (using the same fixed-slot logic as the engine strategy).
        target_arr = np.full_like(sig, np.nan)
        target_arr[:] = sig
        raw_targets = _daily_targets(target_arr, days_all, ctx.oos_start_idx,
                                     lc["top_n"], lc["buffer"], lc["rebalance_every"])
        daily_targets[name] = {d: [symbols[int(i)] for i in vals] for d, vals in raw_targets.items()}

        # Full-period history returns (from 2019-01-02) for causal leg-weight schedules.
        run_hist_cfg = copy.copy(run_cfg)
        run_hist_cfg.trade_from_bar = ctx.wf_start_idx
        MS.attach_signals(md, close_ns, pad)
        res_hist = ClockEngine(md, MS.BufferedSignalStrategy(
            top_n=lc["top_n"], buffer=lc["buffer"], rebalance_every=lc["rebalance_every"],
            invest=0.95), run_hist_cfg).run()
        h_days, h_rets = MS.run_daily_series(res_hist, openmap)
        hist_returns[name] = {d: float(r) for d, r in zip(h_days, h_rets, strict=True)}

    # Persist daily target table as a standalone artifact in the study output folder.
    _dump_json(ctx.out_dir / "leg_daily_targets.json", daily_targets)
    payload = {
        "metrics": metrics,
        "signalsHash": {name: float(np.nanmean(signals[name])) for name in LEG_NAMES},
        "historyReturns": hist_returns,
        "generatedAt": datetime.now(UTC).isoformat(),
    }
    if use_cache:
        MS._save_pickle(cache_path, payload)
    print(f"[study] phase legs done in {time.time() - t0:.1f}s", flush=True)
    return payload


# ── Phase: track1 ─────────────────────────────────────────────────────────────────────────────

LEG_BASE_EXPOSURE = 0.95  # single-leg runs already embed invest=0.95 cash buffer


def _layer_a_effective_weights(schedule: dict[str, Any], days: list[str], columns: list[str]) -> tuple[pd.DataFrame, pd.Series]:
    """Shift the FULL-HISTORY schedule one bar before slicing to OOS days.

    A decision made at close t is only tradable at nextOpen t+1, so the OOS first
    day (2021-01-04) must consume the 2020-12-31 close decision, not 2021-01-04's.
    """
    idx = pd.DatetimeIndex(pd.to_datetime(days, utc=True))
    wdf = schedule.get("weights") if isinstance(schedule, dict) else schedule
    eser = schedule.get("exposure") if isinstance(schedule, dict) else None
    if not isinstance(wdf, pd.DataFrame):
        raise ValueError("layer A schedule requires a full-history weights DataFrame")
    if not isinstance(eser, pd.Series):
        raise ValueError("layer A schedule requires a full-history exposure Series")
    w_eff = wdf.reindex(columns=columns).shift(1).reindex(index=idx)
    e_eff = eser.shift(1).reindex(index=idx)
    if not np.isfinite(w_eff.to_numpy(dtype=np.float64)).all():
        raise ValueError("layer A shifted weights have missing/non-finite OOS rows; full-history schedule must cover prior bar")
    if not np.isfinite(e_eff.to_numpy(dtype=np.float64)).all():
        raise ValueError("layer A shifted exposure has missing/non-finite OOS rows; full-history schedule must cover prior bar")
    return w_eff, e_eff


def _layer_a_backtest(returns_df: pd.DataFrame, schedule: dict[str, Any],
                      days: list[str], ew_series: pd.Series, idx_series: pd.Series,
                      scheme: str, *, columns: list[str] | None = None,
                      base_exposure: float = LEG_BASE_EXPOSURE) -> dict[str, Any]:
    if base_exposure <= 0.0:
        raise ValueError("base_exposure must be positive")
    cols = list(columns) if columns is not None else [str(c) for c in returns_df.columns]
    idx = pd.DatetimeIndex(pd.to_datetime(days, utc=True))
    rets = returns_df.reindex(index=idx, columns=cols).to_numpy(dtype=np.float64)
    w_eff_df, e_eff_ser = _layer_a_effective_weights(schedule, days, cols)
    w_eff = w_eff_df.to_numpy(dtype=np.float64)
    e_eff = e_eff_ser.to_numpy(dtype=np.float64)
    # Single-leg returns already embed invest=0.95.  Scale by exposure/0.95 so
    # e=0.95 is 1:1 comparable (no second 0.95 multiplication); P4/P6 scale down
    # proportionally via their causal target-vol exposure.
    scale = e_eff / float(base_exposure)
    risky = w_eff * scale[:, None]
    gross = np.nansum(risky * rets, axis=1)
    prev = np.vstack([np.zeros((1, risky.shape[1])), risky[:-1]])
    delta = risky - prev
    stamp_rate = np.array([0.0005 if d >= "2023-08-28" else 0.001 for d in days], dtype=np.float64)
    cost = np.maximum(delta, 0.0).sum(axis=1) * 0.0008 + np.maximum(-delta, 0.0).sum(axis=1) * (0.0008 + stamp_rate)
    net = gross - cost
    # Leg-level one-way turnover = 0.5 * sum|delta risky weights| per day annualized.
    one_way = float((0.5 * np.abs(delta).sum(axis=1)).mean() * 252.0)
    m = _series_metrics(days, net, ew_series, idx_series, turnover=one_way, costs_total=float(cost.sum()))
    m["grossCagr"] = float(MS.perf_metrics(gross, risk_free=0.0)["cagr"])
    m["layer"] = "A_leg_returns"
    m["scheme"] = scheme
    m["layerACostAssumption"] = (
        "Single-leg daily returns already embed invest=0.95; Layer A scales by exposure/0.95 so e=0.95 is 1:1 comparable "
        "(no double 0.95); full-history schedule shifted 1 bar for nextOpen; leg-weight rebalance cost 3bp commission + "
        "5bp slippage buys, sells add historical stamp duty (10bp/5bp)."
    )
    return m


def run_track1(ctx: _Context, use_cache: bool = True) -> dict[str, Any]:
    cache_path = ctx.cache / "track1.pkl"
    cached = MS._load_pickle(cache_path) if use_cache else None
    if cached is not None:
        print("[cache] reused track1 phase", flush=True)
        return cached
    legs = run_legs(ctx, use_cache)
    p = ctx.pan()
    loader = ctx.loader
    panel = p["panel_800"]
    benches = ctx.benches()
    t0 = time.time()
    signals = compute_track1_signals(panel, p["elig_500"], p["elig_300"], panel.shares, p["data"]["shares_flt"][:, p["cols_800"]])
    md, cfg, specs, openmap = ctx.md_800()
    close_ns = loader.close_times_ms.astype(np.int64) * NS_PER_MS
    symbols = [sp.symbol for sp in specs]
    MS.attach_signals(md, close_ns, {name: signals[name] for name in LEG_NAMES})

    # Full-history leg returns DataFrame indexed by panel dates for causal schedules.
    hist = pd.DataFrame(index=panel.dates, dtype=np.float64)
    for name in LEG_NAMES:
        s = pd.Series(legs["historyReturns"][name], dtype=np.float64)
        s.index = pd.DatetimeIndex(pd.to_datetime(s.index, utc=True))
        hist[name] = s.reindex(hist.index)
    oos_days = [d for i, d in enumerate(loader.index_days) if i >= ctx.oos_start_idx]
    leg_oos = _leg_oos_returns(legs).reindex(index=pd.DatetimeIndex(pd.to_datetime(oos_days, utc=True)))
    # Align leg OOS returns to all sessions (fill 0 when a leg had no return row).
    leg_oos_full = leg_oos.reindex(index=pd.DatetimeIndex(pd.to_datetime(oos_days, utc=True)))
    leg_oos_full = leg_oos_full.fillna(0.0)

    schedules_out: dict[str, Any] = {}
    layerA: dict[str, Any] = {}
    layerB3: dict[str, Any] = {}
    layerB1: dict[str, Any] = {}
    snapshots_out: dict[str, Any] = {}

    for scheme in TRACK1_SCHEMES:
        cfg_s = OBLIB.SCHEMES[scheme]
        cols = ["#8", "S3", "S7"] if cfg_s["legs"] == 3 else ["#8", "S3", "S7", "A4"]
        hist_sub = hist[cols]
        sched = OBLIB.compute_leg_weight_schedule(hist_sub, scheme, rebalance_every=20)
        oos_diag = [d for d in sched["diagnostics"] if str(d.get("date"))[:10] >= OOS_START]
        warmup_diag = [d for d in sched["diagnostics"] if str(d.get("date"))[:10] < OOS_START]
        def _method_counts(items: list[dict[str, Any]]) -> dict[str, int]:
            counts: dict[str, int] = {}
            for d in items:
                mkey = str(d.get("method"))
                counts[mkey] = counts.get(mkey, 0) + 1
            return counts
        schedules_out[scheme] = {
            "scheme": scheme, "columns": list(cols),
            "diagnostics": sched["diagnostics"],
            "weights": {str(d.date()): {c: float(sched["weights"].iloc[i][c]) for c in cols}
                        for i, d in enumerate(sched["weights"].index) if i % 20 == 0},
            "exposure": {str(d.date()): float(sched["exposure"].iloc[i])
                         for i, d in enumerate(sched["exposure"].index) if i % 20 == 0},
            "bounds": sched["bounds"], "targetVol": sched["targetVol"],
            "fallbackCount": sum(1 for d in sched["diagnostics"] if d.get("fallback")),
            "methodCounts": _method_counts(sched["diagnostics"]),
            "oosEvaluationCount": len(oos_diag),
            "oosFallbackCount": sum(1 for d in oos_diag if d.get("fallback")),
            "oosMethodCounts": _method_counts(oos_diag),
            "warmupEvaluationCount": len(warmup_diag),
            "warmupFallbackCount": sum(1 for d in warmup_diag if d.get("fallback")),
            "warmupMethodCounts": _method_counts(warmup_diag),
        }

        # Layer A: full-history schedule shifted 1 bar, no double 0.95 (per prereg).
        layerA[scheme] = _layer_a_backtest(
            leg_oos_full[cols], sched, oos_days, benches["ew_800"], benches["idx_906"], scheme, columns=cols)
        print(f"[study] track1 LayerA {scheme}: cagr={layerA[scheme]['cagr']:.4f} "
              f"sharpe={layerA[scheme]['sharpe0']:.3f} mdd={layerA[scheme]['maxDrawdown']:.3f}", flush=True)

        # Layer B (stock-level aggregated engine), 3M main and 1M sensitivity.
        leg_specs = []
        for name in cols:
            lc = LEG_CONFIG[name]
            leg_specs.append({
                "name": name, "signal": name,
                "top_n": lc["top_n"], "buffer": lc["buffer"], "rebalance_every": lc["rebalance_every"],
            })
        for capital, target_dict in ((3_000_000.0, layerB3), (1_000_000.0, layerB1)):
            run_cfg = copy.copy(cfg)
            run_cfg.initial_capital = capital
            run_cfg.trade_from_bar = ctx.oos_start_idx
            strat = OBLIB.MultiLegPortfolioStrategy(
                leg_specs, weight_schedule=sched, rebalance_every=20,
                weight_drift_threshold=0.03, exposure_change_threshold=0.05,
                individual_deadband=0.0025, invest=0.95,
            )
            res = ClockEngine(md, strat, run_cfg).run()
            m = MS.evaluate_result(loader, res, openmap, benches["ew_800"], benches["idx_906"], symbols)
            m["capital"] = capital
            m["layer"] = "B_stock_level"
            m["scheme"] = scheme
            m["rebalanceCount"] = int(getattr(strat, "rebalance_count", 0))
            m["submittedOrderCalls"] = int(getattr(strat, "submitted_orders_calls", 0))
            snaps = list(getattr(strat, "snapshots", []) or [])
            eval_rows = [
                {
                    "date": str(loader.index_days[int(s["barIndex"])]) if int(s["barIndex"]) < len(loader.index_days) else None,
                    "barIndex": int(s["barIndex"]),
                    "targetLegWeights": s.get("targetLegWeights"),
                    "actualLegWeights": s.get("actualLegWeights"),
                    "actualExposure": s.get("actualExposure"),
                    "targetExposure": s.get("targetExposure"),
                    "drift": s.get("drift"),
                    "exposureChange": s.get("exposureChange"),
                    "weightEvalDue": s.get("weightEvalDue"),
                    "legTrigger": s.get("legTrigger"),
                    "weightTrigger": s.get("weightTrigger"),
                    "triggered": s.get("triggered"),
                    "rebalanced": s.get("rebalanced"),
                    "deadbandSkipped": len(s.get("skippedDeadband") or []),
                }
                for s in snaps if s.get("weightEvalDue") or s.get("triggered")
            ]
            trigger_count = sum(1 for r in eval_rows if r["rebalanced"])
            m["triggeredRebalances"] = int(trigger_count)
            m["deadbandSkippedTotal"] = int(sum(r["deadbandSkipped"] for r in eval_rows))
            avg_actual_exp = float(np.mean([r["actualExposure"] for r in eval_rows if r["actualExposure"] is not None])) if eval_rows else None
            m["meanActualExposure"] = avg_actual_exp
            max_drift = float(max((r["drift"] or 0.0 for r in eval_rows), default=0.0))
            m["maxObservedDrift"] = max_drift
            m["revealedDriftEvals"] = int(sum(1 for r in eval_rows if (r["drift"] or 0.0) > 0.03))
            target_dict[scheme] = m
            snapshots_out.setdefault(scheme, {})[str(int(capital))] = eval_rows
            print(f"[study] track1 LayerB {scheme} cap={capital/1e6:.0f}M: cagr={m['cagr']:.4f} "
                  f"sharpe={m['sharpe0']:.3f} mdd={m['maxDrawdown']:.3f} turnover={m['turnover']:.2f} "
                  f"rebalances={trigger_count} rejects={m['limitRejects']}/{m['orders']}", flush=True)

    payload = {
        "layerA": layerA, "layerB3M": layerB3, "layerB1M": layerB1,
        "schedules": schedules_out,
        "snapshotEvalRows": snapshots_out,
        "generatedAt": datetime.now(UTC).isoformat(),
    }
    if use_cache:
        MS._save_pickle(cache_path, payload)
    print(f"[study] phase track1 done in {time.time() - t0:.1f}s", flush=True)
    return payload


# ── Phase: track2 ─────────────────────────────────────────────────────────────────────────────

def _run_low_turnover(ctx: _Context, md: Any, cfg: EngineConfig, specs: list[Any], openmap: dict[int, str],
                      benches: dict[str, Any], signal: np.ndarray, name: str, *,
                      top_n: int, buffer: int, rebalance_every: int, sticky_sigma: float,
                      ew_key: str = "ew_800", idx_key: str = "idx_906",
                      capital: float = 1_000_000.0) -> tuple[dict[str, Any], Any]:
    loader = ctx.loader
    close_ns = loader.close_times_ms.astype(np.int64) * NS_PER_MS
    MS.attach_signals(md, close_ns, {"signal": signal})
    run_cfg = copy.copy(cfg)
    run_cfg.initial_capital = capital
    run_cfg.trade_from_bar = ctx.oos_start_idx
    strat = OBLIB.LowTurnoverSignalStrategy(
        top_n=top_n, buffer=buffer, rebalance_every=rebalance_every, invest=0.95,
        sticky_sigma=sticky_sigma, signal_name="signal")
    res = ClockEngine(md, strat, run_cfg).run()
    m = MS.evaluate_result(loader, res, openmap, benches[ew_key], benches[idx_key],
                           [sp.symbol for sp in specs])
    return m, strat


def _uniqueness(signal: np.ndarray, eligible: np.ndarray, oos_start_idx: int,
                rebalance_every: int, top_n: int = 20) -> dict[str, Any]:
    idxs = list(range(oos_start_idx, signal.shape[0], max(int(rebalance_every), 1)))
    return OBLIB.top_n_uniqueness_diagnostics(signal, eligible, idxs, top_n=top_n)


def _latest_from_signal(loader: MarketLoader, data: dict[str, Any], panel: SignalPanel, signal: np.ndarray,
                        eligible: np.ndarray, col_indices: list[int], top_n: int = 20) -> list[dict[str, Any]]:
    return MS._top20_latest(loader, data, panel, signal, eligible, col_indices)[:top_n]


def run_track2(ctx: _Context, use_cache: bool = True) -> dict[str, Any]:
    cache_path = ctx.cache / "track2.pkl"
    cached = MS._load_pickle(cache_path) if use_cache else None
    if cached is not None:
        print("[cache] reused track2 phase", flush=True)
        return cached
    p = ctx.pan()
    loader = ctx.loader
    panel = p["panel_800"]
    benches = ctx.benches()
    bundle = _track2_bundle(ctx, use_cache=use_cache)
    signals = bundle["signals"]
    eligible = bundle["eligible"]
    t0 = time.time()
    md, cfg, specs, openmap = ctx.md_800()

    metrics: dict[str, Any] = {}
    uniqueness: dict[str, Any] = {}
    snapshots_summary: dict[str, Any] = {}
    latest: dict[str, Any] = {}
    data = p["data"]
    cols_800 = p["cols_800"]
    for name in TRACK2_NAMES:
        sc = TRACK2_STRATEGY[name]
        sig = signals[name]
        m, strat = _run_low_turnover(
            ctx, md, cfg, specs, openmap, benches, sig, name,
            top_n=sc["top_n"], buffer=sc["buffer"], rebalance_every=sc["rebalance_every"],
            sticky_sigma=sc["sticky_sigma"], ew_key="ew_800", idx_key="idx_906")
        metrics[name] = m
        uniqueness[name] = _uniqueness(sig, eligible, ctx.oos_start_idx, sc["rebalance_every"], sc["top_n"])
        snapshots = list(getattr(strat, "snapshots", []) or [])
        snapshots_summary[name] = {
            "rebalanceSnapshots": len(snapshots),
            "lastChosen": snapshots[-1]["chosen"] if snapshots else [],
            "lastDate": loader.index_days[int(snapshots[-1]["barIndex"])] if snapshots else None,
            "firstChosen": snapshots[0]["chosen"] if snapshots else [],
        }
        latest[name] = _latest_from_signal(loader, data, panel, sig, eligible, cols_800, sc["top_n"])
        print(f"[study] track2 {name}: cagr={m['cagr']:.4f} sharpe={m['sharpe0']:.3f} "
              f"mdd={m['maxDrawdown']:.3f} turnover={m['turnover']:.2f} rejects={m['limitRejects']}/{m['orders']}",
              flush=True)

    # Ridge(alpha=300) linear control on identical features/splits/target and M3 strategy.
    ridge_m, ridge_strat = _run_low_turnover(
        ctx, md, cfg, specs, openmap, benches, signals["RIDGE300"], "RIDGE300",
        top_n=20, buffer=60, rebalance_every=20, sticky_sigma=0.0, ew_key="ew_800", idx_key="idx_906")
    metrics["RIDGE300"] = ridge_m
    uniqueness["RIDGE300"] = _uniqueness(signals["RIDGE300"], eligible, ctx.oos_start_idx, 20, 20)
    latest["RIDGE300"] = _latest_from_signal(loader, data, panel, signals["RIDGE300"], eligible, cols_800, 20)
    print(f"[study] track2 RIDGE300: cagr={ridge_m['cagr']:.4f} sharpe={ridge_m['sharpe0']:.3f} "
          f"mdd={ridge_m['maxDrawdown']:.3f} turnover={ridge_m['turnover']:.2f}", flush=True)

    payload = {
        "metrics": metrics,
        "uniqueness": uniqueness,
        "snapshotsSummary": snapshots_summary,
        "latestTop20": latest,
        "signalDiagnostics": bundle["signalDiagnostics"],
        "slowFactorDiagnostics": bundle["slowFactorDiagnostics"],
        "hardFilterCoverage": bundle["hardFilterCoverage"],
        "mlWindowCounts": bundle["mlWindowCounts"],
        "generatedAt": datetime.now(UTC).isoformat(),
    }
    if use_cache:
        MS._save_pickle(cache_path, payload)
    print(f"[study] phase track2 done in {time.time() - t0:.1f}s", flush=True)
    return payload


# ── Phase: wf ──────────────────────────────────────────────────────────────────────────────────

def run_wf(ctx: _Context, use_cache: bool = True) -> dict[str, Any]:
    cache_path = ctx.cache / "wf.pkl"
    cached = MS._load_pickle(cache_path) if use_cache else None
    if cached is not None:
        print("[cache] reused wf phase", flush=True)
        return cached
    loader = ctx.loader
    benches = ctx.benches()
    bundle = _track2_bundle(ctx, use_cache=use_cache)
    signals = bundle["signals"]
    md, cfg, specs, openmap = ctx.md_800()
    close_ns = loader.close_times_ms.astype(np.int64) * NS_PER_MS
    wf_results: dict[str, Any] = {}
    for name in TRACK2_NAMES:
        sc = TRACK2_STRATEGY[name]
        t0 = time.time()
        MS.attach_signals(md, close_ns, {"signal": signals[name]})
        md_wf = MS._slice_md_for_wf(md, ctx.wf_start_idx)
        run_cfg = copy.copy(cfg)
        run_cfg.initial_capital = 1_000_000.0
        run_cfg.trade_from_bar = 0
        axes = [{"name": "top_n", "values": [sc["top_n"]]},
                {"name": "buffer", "values": [sc["buffer"]]}]
        wf = run_walk_forward(
            md_wf, axes, run_cfg,
            strategy_factory=lambda params, s=sc: OBLIB.LowTurnoverSignalStrategy(
                top_n=int(params["top_n"]), buffer=int(params["buffer"]),
                rebalance_every=int(s["rebalance_every"]), invest=0.95,
                sticky_sigma=float(s["sticky_sigma"]), signal_name="signal"),
            window_type="rolling", train_months=24, test_months=6, unit="month",
            pick_by="sharpe", include_run_result=True,
        )
        oos_res = wf.pop("runResult")
        m = MS.evaluate_result(loader, oos_res, openmap, benches["ew_800"], benches["idx_906"],
                               [sp.symbol for sp in specs])
        windows = [
            {k: w.get(k) for k in (
                "window", "trainFrom", "trainTo", "testFrom", "testTo", "pickedParams",
                "pickedValue", "sharpeTraded", "oosReturn", "oosMaxDrawdown", "trades",
                "trainFailedCount")}
            for w in wf.get("windows", [])
        ]
        wf_results[name] = {
            "metrics": m, "windows": windows, "efficiency": wf.get("efficiency"),
            "handoff": wf.get("handoff"), "totalHandoffCloseCost": wf.get("totalHandoffCloseCost"),
            "trainMonths": wf.get("trainMonths"), "testMonths": wf.get("testMonths"),
            "axes": axes,
        }
        print(f"[study] wf {name}: cagr={m['cagr']:.4f} sharpe={m['sharpe0']:.3f} "
              f"windows={len(windows)} ({time.time() - t0:.1f}s)", flush=True)
    if use_cache:
        MS._save_pickle(cache_path, wf_results)
    return wf_results


# ── Phase: g07 lookahead ───────────────────────────────────────────────────────────────────────

def _lookahead_code_track2(name: str) -> str:
    key = "M3" if name in ("M4", "M5") else name
    return f'''def compute(data):
    from scripts.quant_option_b_study import compute_track2_signal
    return compute_track2_signal(data._panel, "{key}")
'''


def _lookahead_code_a4() -> str:
    return '''def compute(data):
    from scripts import quant_option_b_lib as OBLIB
    return OBLIB.compute_a4_frog_pan_score(data._panel).to_numpy(dtype=float)
'''


def _perturb_prefix_check_base_signals(panel: SignalPanel, elig_500: np.ndarray, elig_300: np.ndarray,
                                       shares: np.ndarray | None, shares_flt: np.ndarray | None,
                                       cutoff_idx: int) -> dict[str, Any]:
    pert = _perturb_panel_after(panel, cutoff_idx, seed=20261223)
    orig = compute_track1_signals(panel, elig_500, elig_300, shares, shares_flt)
    new = compute_track1_signals(pert, elig_500, elig_300, shares, shares_flt)
    out = {}
    ok_all = True
    stop = cutoff_idx + 1
    for name in LEG_NAMES:
        a = orig[name][:stop]
        b = new[name][:stop]
        exact = bool(OBLIB.LIB._bit_equal(a, b)[0])
        out[name] = {"exact": exact, "checkedCells": int(a.size)}
        ok_all &= exact
    return {"exact": bool(ok_all), "legs": out}


def run_g07(ctx: _Context, use_cache: bool = True) -> dict[str, Any]:
    cache_path = ctx.cache / "g07.pkl"
    cached = MS._load_pickle(cache_path) if use_cache else None
    if cached is not None:
        print("[cache] reused g07 phase", flush=True)
        return cached
    p = ctx.pan()
    panel_800 = p["panel_800"]
    panel_300 = p["panel_300"]
    legs = run_legs(ctx, use_cache)
    hist = pd.DataFrame(index=panel_800.dates, dtype=np.float64)
    for name in LEG_NAMES:
        s = pd.Series(legs["historyReturns"][name], dtype=np.float64)
        s.index = pd.DatetimeIndex(pd.to_datetime(s.index, utc=True))
        hist[name] = s.reindex(hist.index)
    t0 = time.time()
    cutoff_date = "2024-06-28"
    g07 = OBLIB.g07_option_b_check(panel_800, panel_300, hist, cutoff_date=cutoff_date)
    print(f"[study] g07_option_b_check passed={g07['passed']} ({time.time() - t0:.1f}s)", flush=True)
    cutoff_idx = int(g07["cutoffIndex"])
    base_sig_check = _perturb_prefix_check_base_signals(
        panel_800, p["elig_500"], p["elig_300"], panel_800.shares,
        p["data"]["shares_flt"][:, p["cols_800"]], cutoff_idx)
    print(f"[study] base signal G07 bit-exact={base_sig_check['exact']}", flush=True)

    lookahead: dict[str, Any] = {}
    # A4 full-chain truncation check on CSI 300 panel.
    t0 = time.time()
    la_a4 = check_signal_lookahead(_lookahead_code_a4(), panel_300, cutoff_fractions=(0.5, 0.75))
    lookahead["A4"] = {
        "status": la_a4.get("status"), "leaked": la_a4.get("leaked"),
        "maxDiff": la_a4.get("maxDiff"), "checkedCutoffs": la_a4.get("checkedCutoffs"),
        "scopeNote": la_a4.get("scopeNote"),
        "scope": "full A4 path-smoothed momentum chain (MAD3/zscore/N1 industry+size)",
    }
    print(f"[study] lookahead A4: {la_a4.get('status')} ({time.time() - t0:.1f}s)", flush=True)

    # M4/M5 reuse the M3 signal; check M1, M2, M3 full chain once each.
    for name in ("M1", "M2", "M3"):
        t0 = time.time()
        la = check_signal_lookahead(_lookahead_code_track2(name), panel_800, cutoff_fractions=(0.5, 0.75))
        lookahead[name] = {
            "status": la.get("status"), "leaked": la.get("leaked"),
            "maxDiff": la.get("maxDiff"), "checkedCutoffs": la.get("checkedCutoffs"),
            "scopeNote": la.get("scopeNote"),
            "scope": "full M chain (SLOW_V2 factors + HARD_FILTER + neutralization/ensemble)",
        }
        print(f"[study] lookahead {name}: {la.get('status')} ({time.time() - t0:.1f}s)", flush=True)
    for name in ("M4", "M5"):
        lookahead[name] = {**lookahead["M3"], "reusedSignalFrom": "M3"}
    payload = {"g07": g07, "baseSignalPerturbation": base_sig_check,
               "lookahead": lookahead, "cutoffDate": cutoff_date,
               "generatedAt": datetime.now(UTC).isoformat()}
    if use_cache:
        MS._save_pickle(cache_path, payload)
    return payload


# ── Phase: assemble ────────────────────────────────────────────────────────────────────────────

def run_assemble(ctx: _Context, use_cache: bool = True) -> dict[str, Any]:
    for fname in ("legs.pkl", "track1.pkl", "track2.pkl", "wf.pkl", "g07.pkl"):
        if not (ctx.cache / fname).is_file():
            raise RuntimeError(f"--phase assemble requires cache/{fname} (run all phases first).")
    legs = MS._load_pickle(ctx.cache / "legs.pkl")
    t1 = MS._load_pickle(ctx.cache / "track1.pkl")
    t2 = MS._load_pickle(ctx.cache / "track2.pkl")
    wf = MS._load_pickle(ctx.cache / "wf.pkl")
    g07 = MS._load_pickle(ctx.cache / "g07.pkl")
    p = ctx.pan()

    base_metrics = {name: legs["metrics"][name] for name in ("#8", "S3", "S7")}
    max_base_sharpe = max(base_metrics[n]["sharpe0"] for n in ("#8", "S3", "S7"))
    g07_passed = bool(g07["g07"]["passed"])
    base_sig_exact = bool(g07["baseSignalPerturbation"]["exact"])
    a4_clean = lookahead_status(g07, "A4") == "clean"

    # T1 gates
    t1_gates: dict[str, Any] = {}
    for scheme in TRACK1_SCHEMES:
        m = t1["layerB3M"][scheme]
        g1 = bool(m["sharpe0"] >= 0.75 and m["sharpe0"] >= max_base_sharpe + 0.10)
        g2 = bool(m["maxDrawdown"] >= -0.20)
        g3 = bool(m["cagr"] >= 0.075 and m["yearsBeatIdx"] >= 5 and m["yearsBeatEw"] >= 4)
        degenerate = bool(m.get("bankrupt")) or float(m.get("avgHoldings") or 0.0) < 5.0 or (
            m.get("meanGrossExposure") is not None and float(m["meanGrossExposure"]) < 0.20)
        g4 = bool(float(m.get("turnover") or 0.0) <= 4.0 and not degenerate)
        g5 = bool(g07_passed and base_sig_exact and a4_clean)
        t1_gates[scheme] = {
            "T1-G1": g1, "T1-G2": g2, "T1-G3": g3, "T1-G4": g4, "T1-G5": g5,
            "passAll": bool(all([g1, g2, g3, g4, g5])),
            "maxBaseSharpe": float(max_base_sharpe),
            "sharpe": float(m["sharpe0"]), "cagr": float(m["cagr"]),
            "maxDrawdown": float(m["maxDrawdown"]), "turnover": float(m.get("turnover") or 0.0),
            "yearsBeatIdx": int(m["yearsBeatIdx"]), "yearsBeatEw": int(m["yearsBeatEw"]),
            "g07Passed": g07_passed, "baseSignalsExact": base_sig_exact, "a4Lookahead": lookahead_status(g07, "A4"),
        }
    t1_passing = [s for s in TRACK1_SCHEMES if t1_gates[s]["passAll"]]
    selected_t1 = sorted(t1_passing, key=lambda s: (-t1["layerB3M"][s]["sharpe0"], -t1["layerB3M"][s]["calmar"]))[:1]
    t1_gates["T1-G6"] = {"selected": selected_t1, "count": len(selected_t1), "passing": sorted(t1_passing)}

    # T2 gates
    t2_gates: dict[str, Any] = {}
    for name in TRACK2_NAMES:
        m = t2["metrics"][name]
        u = t2["uniqueness"][name]
        g1 = bool(m["excessEw"] >= 0.04 and m["excessIdx"] >= 0.06)
        g2 = bool(m["sharpe0"] >= 0.80 and m["sharpe0"] > max_base_sharpe)
        g3 = bool(m["maxDrawdown"] >= -0.25)
        g4 = bool(m["yearsBeatIdx"] >= 5 and m["yearsBeatEw"] >= 4)
        degenerate = bool(m.get("bankrupt")) or float(m.get("avgHoldings") or 0.0) < 5.0 or (
            m.get("meanGrossExposure") is not None and float(m["meanGrossExposure"]) < 0.20)
        median_u = float(u.get("medianUnique") or 0.0)
        latest_u = float((u.get("latest") or {}).get("uniqueScores") or 0.0)
        g5 = bool(float(m.get("turnover") or 0.0) <= 5.0 and not degenerate
                  and median_u >= 18.0 and latest_u >= 18.0)
        # Base overlaps / excess correlations computed below (inserted after).
        t2_gates[name] = {
            "T2-G1": g1, "T2-G2": g2, "T2-G3": g3, "T2-G4": g4, "T2-G5": g5,
            "medianUnique": median_u, "latestUnique": latest_u,
            "sharpe": float(m["sharpe0"]), "cagr": float(m["cagr"]),
            "maxDrawdown": float(m["maxDrawdown"]), "turnover": float(m.get("turnover") or 0.0),
            "excessEw": float(m["excessEw"]), "excessIdx": float(m["excessIdx"]),
            "yearsBeatEw": int(m["yearsBeatEw"]), "yearsBeatIdx": int(m["yearsBeatIdx"]),
            "maxBaseSharpe": float(max_base_sharpe),
        }
    # Cross track2 vs bases overlap/corr using monthly holdings & own-benchmark excess returns.
    all_for_cross = {
        **{name: t2["metrics"][name] for name in TRACK2_NAMES},
        **{name: base_metrics[name] for name in ("#8", "S3", "S7")},
    }
    overlap = MS._overlap_matrix(all_for_cross)
    corr = MS._corr_matrix(all_for_cross)
    for name in TRACK2_NAMES:
        o_vals = [overlap[name][b] for b in ("#8", "S3", "S7")]
        c_vals = [corr[name][b] for b in ("#8", "S3", "S7")]
        max_o, max_c = max(o_vals), max(c_vals)
        look_ok = all(lookahead_status(g07, mn) == "clean" for mn in TRACK2_NAMES)
        g6 = bool(max_o <= 0.25 and max_c <= 0.50)
        g7ok = bool(g07_passed and look_ok)
        t2_gates[name].update({
            "T2-G6": g6, "T2-G7": g7ok,
            "maxOverlapWithBase": float(max_o), "maxCorrWithBase": float(max_c),
            "overlaps": {b: float(overlap[name][b]) for b in ("#8", "S3", "S7")},
            "corrs": {b: float(corr[name][b]) for b in ("#8", "S3", "S7")},
            "g07Passed": g07_passed,
            "lookaheadStatuses": {mn: lookahead_status(g07, mn) for mn in TRACK2_NAMES},
        })
        pass_all = all(t2_gates[name][g] for g in ("T2-G1", "T2-G2", "T2-G3", "T2-G4", "T2-G5", "T2-G6", "T2-G7"))
        t2_gates[name]["passAll"] = bool(pass_all)
    t2_passing = [n for n in TRACK2_NAMES if t2_gates[n]["passAll"]]
    selected_t2 = sorted(t2_passing, key=lambda n: -t2["metrics"][n]["sharpe0"])[:2]
    t2_gates_selection = {"selected": selected_t2, "count": len(selected_t2), "passing": sorted(t2_passing)}

    summary = {
        "generatedAt": datetime.now(UTC).isoformat(),
        "oosStart": OOS_START, "oosEnd": OOS_END,
        "sessions": len(ctx.loader.index_days),
        "corporateActions": p["data"].get("ca_stats"),
        "legBaselines": {name: _strip_metrics(legs["metrics"][name]) for name in LEG_NAMES},
        "track1": {
            "layerA": {s: _strip_metrics(t1["layerA"][s]) for s in TRACK1_SCHEMES},
            "layerB3M": {s: _strip_metrics(t1["layerB3M"][s]) for s in TRACK1_SCHEMES},
            "layerB1M": {s: _strip_metrics(t1["layerB1M"][s]) for s in TRACK1_SCHEMES},
            "schedules": t1["schedules"],
            "gates": t1_gates,
        },
        "track2": {
            "metrics": {n: _strip_metrics(t2["metrics"][n]) for n in (*TRACK2_NAMES, "RIDGE300")},
            "walkForward": {
                n: {**{k: v for k, v in wf[n].items() if k not in ("metrics",)},
                    "metrics": _strip_metrics(wf[n]["metrics"])}
                for n in TRACK2_NAMES
            },
            "uniqueness": t2["uniqueness"],
            "gates": t2_gates,
            "gateSelection": t2_gates_selection,
            "signalDiagnostics": t2["signalDiagnostics"],
            "slowFactorDiagnostics": t2["slowFactorDiagnostics"],
            "hardFilterCoverage": t2["hardFilterCoverage"],
            "mlWindowCounts": t2["mlWindowCounts"],
            "snapshotsSummary": t2["snapshotsSummary"],
            "overlapMatrix": {n: {b: float(overlap[n][b]) for b in ("#8", "S3", "S7")} for n in TRACK2_NAMES},
            "excessCorrMatrix": {n: {b: float(corr[n][b]) for b in ("#8", "S3", "S7")} for n in TRACK2_NAMES},
        },
        "g07": {
            "optionB": g07["g07"], "baseSignalPerturbation": g07["baseSignalPerturbation"],
            "lookahead": g07["lookahead"], "cutoffDate": g07.get("cutoffDate"),
        },
    }
    _dump_json(ctx.out_dir / "results.json", summary)

    # yearly.csv and daily_returns.csv
    rows_yearly = []
    for group, metrics_dict in (
        ("leg", legs["metrics"]),
        ("track1_layerA", t1["layerA"]),
        ("track1_3M", t1["layerB3M"]),
        ("track1_1M", t1["layerB1M"]),
        ("track2", t2["metrics"]),
        ("track2_wf", {n: wf[n]["metrics"] for n in TRACK2_NAMES}),
    ):
        for name, m in metrics_dict.items():
            for y, row in (m.get("yearly") or {}).items():
                rows_yearly.append({"group": group, "strategy": name, "year": y, **row})
    pd.DataFrame(rows_yearly).to_csv(ctx.out_dir / "yearly.csv", index=False)

    rows_daily = []
    for group, metrics_dict in (
        ("leg", legs["metrics"]),
        ("track1_layerA", t1["layerA"]),
        ("track1_3M", t1["layerB3M"]),
        ("track1_1M", t1["layerB1M"]),
        ("track2", t2["metrics"]),
    ):
        for name, m in metrics_dict.items():
            for day, r in (m.get("dailyReturns") or {}).items():
                rows_daily.append({
                    "group": group, "strategy": name, "date": day, "ret": r,
                    "ew": (m.get("dailyEw") or {}).get(day),
                    "idx": (m.get("dailyIdx") or {}).get(day),
                })
    pd.DataFrame(rows_daily).to_csv(ctx.out_dir / "daily_returns.csv", index=False)

    # leg_weights.json: target schedules (decision bars) + layer-B real actual weights at evaluations.
    leg_weights = {
        "schemes": {
            s: {
                "columns": t1["schedules"][s]["columns"],
                "targetWeights": t1["schedules"][s]["weights"],
                "targetExposure": t1["schedules"][s]["exposure"],
                "bounds": t1["schedules"][s]["bounds"],
                "targetVol": t1["schedules"][s]["targetVol"],
                "fallbackCount": t1["schedules"][s]["fallbackCount"],
                "methodCounts": t1["schedules"][s]["methodCounts"],
            } for s in TRACK1_SCHEMES
        },
        "layerEvalRows3M": t1["snapshotEvalRows"],
    }
    _dump_json(ctx.out_dir / "leg_weights.json", leg_weights)

    latest_all = {"track2": t2["latestTop20"]}
    _dump_json(ctx.out_dir / "latest_top20.json", latest_all)
    print(f"[study] phase assemble done -> {ctx.out_dir}", flush=True)
    return summary


def lookahead_status(g07_payload: dict[str, Any], name: str) -> str | None:
    item = (g07_payload.get("lookahead") or {}).get(name) or {}
    return item.get("status")


# ── entry point ────────────────────────────────────────────────────────────────────────────────

def run_study(out_dir: Path, *, phase: str = "all", use_cache: bool = True) -> dict[str, Any]:
    if phase not in PHASES:
        raise ValueError(f"Unknown --phase {phase!r}; expected one of {', '.join(PHASES)}.")
    t0 = time.time()
    ctx = _Context(Path(out_dir), use_cache=use_cache)
    if phase == "legs":
        res = run_legs(ctx, use_cache=use_cache)
        return {"phase": "legs", "legs": {k: {"cagr": v["cagr"], "sharpe0": v["sharpe0"]}
                                          for k, v in res["metrics"].items()}}
    if phase == "track1":
        res = run_track1(ctx, use_cache=use_cache)
        return {"phase": "track1", "layerB3M": {k: {"cagr": v["cagr"], "sharpe0": v["sharpe0"],
                                                    "maxDrawdown": v["maxDrawdown"]}
                                                for k, v in res["layerB3M"].items()}}
    if phase == "track2":
        res = run_track2(ctx, use_cache=use_cache)
        return {"phase": "track2", "metrics": {k: {"cagr": v["cagr"], "sharpe0": v["sharpe0"],
                                                   "maxDrawdown": v["maxDrawdown"]}
                                               for k, v in res["metrics"].items()}}
    if phase == "wf":
        res = run_wf(ctx, use_cache=use_cache)
        return {"phase": "wf", "windows": {k: len(v["windows"]) for k, v in res.items()}}
    if phase == "g07":
        res = run_g07(ctx, use_cache=use_cache)
        return {"phase": "g07", "passed": res["g07"]["passed"],
                "lookahead": {k: v.get("status") for k, v in res["lookahead"].items()}}
    if phase == "assemble":
        res = run_assemble(ctx, use_cache=use_cache)
        return {"phase": "assemble", "selectedTrack1": res["track1"]["gates"]["T1-G6"]["selected"],
                "selectedTrack2": res["track2"]["gateSelection"]["selected"]}
    # all
    run_legs(ctx, use_cache=use_cache)
    run_track1(ctx, use_cache=use_cache)
    run_track2(ctx, use_cache=use_cache)
    run_wf(ctx, use_cache=use_cache)
    run_g07(ctx, use_cache=use_cache)
    res = run_assemble(ctx, use_cache=use_cache)
    print(f"[study] all phases done in {time.time() - t0:.1f}s", flush=True)
    return {"phase": "all", "selectedTrack1": res["track1"]["gates"]["T1-G6"]["selected"],
            "selectedTrack2": res["track2"]["gateSelection"]["selected"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT_DEFAULT)
    parser.add_argument("--phase", choices=PHASES, default="all")
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args(argv)
    run_study(args.out.resolve(), phase=args.phase, use_cache=not args.no_cache)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
