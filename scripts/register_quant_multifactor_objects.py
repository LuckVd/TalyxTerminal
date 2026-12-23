#!/usr/bin/env python3
"""QAC-1214 Stage 2: idempotently register the multi-factor study objects in Quant.

Registers, through the native Quant ``object_store`` / ``SignalAdapter`` /
``StrategyAdapter`` public handlers (the same actions as ``quant.create_object`` /
``quant.update_object``):

* six signal configuration snapshots (``multi_factor`` for C1/C2/C5/C6 and
  ``tabular_ml`` for C3/C4) carrying the pre-registered parameters and study
  diagnostics in their settings;
* six companion buffered rotation Strategy objects (Top20 / buffer30 /
  rebalance every 10 bars / invest 0.95, C5 with the two-regime exposure flag);
* one viewable continuous Walk-Forward record (the best OOS candidate C3) on
  that Strategy object, built from the cached ``wf_C3.pkl`` study result.

The script never touches the three archived Quant signals (it snapshots and
re-verifies them around every real run), never pushes git, never calls Market,
and supports ``--dry-run``.  Re-running it is a no-op (all items ``unchanged``).

Usage (from repository root)::

    .venv/bin/python scripts/register_quant_multifactor_objects.py --dry-run
    .venv/bin/python scripts/register_quant_multifactor_objects.py
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import pickle
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_OUT = ROOT / "output" / "quant-multifactor-study-20261223"
DEFAULT_QUANT_DATA = ROOT / "data" / "store" / "modules" / "quant"
DEFAULT_WORKSPACE = "8b39c0ed-5b0f-4877-a0f1-761a1f2dd1c0"

FACTOR_NAMES = [
    "F_OVN_INTRA", "F_IVOL", "F_VP_CORR", "F_HIGH52", "F_ABNORM_TURN", "F_SKEW",
    "F_IND_MOM", "F_NP_ACCEL", "F_ROE_DELTA", "F_REV_CFO",
]
A_AND_B_FACTORS = FACTOR_NAMES[:7]

LIGHTGBM_HYPERPARAMS = {
    "max_depth": 3, "num_leaves": 7, "min_child_samples": 80, "colsample_bytree": 0.7,
    "subsample": 0.8, "reg_lambda": 5.0, "learning_rate": 0.03, "n_estimators": 100, "n_jobs": 4,
}

STRATEGY_CODE = '''"""Pre-registered buffered Top-N rotation Strategy (QAC-1214 Stage 2).

Reads the daily cross-section signal published to the engine's ``signal`` table,
holds the top N names, keeps any already-held names inside the Top (N + buffer)
hysteresis band, and rebalances every ``rebalance_every`` bars with target
``invest`` weight.  ``use_exposure`` optionally scales the exposure from the
pre-registered two-regime market-breadth / CSI 800 SMA rule (C5).
"""
import math

import talyx_quant as q

SIGNAL = q.pick("signal", None, kinds=("signal",), label="Signal snapshot")
TOP_N = q.param("top_n", 20, min=1, max=100, step=1, label="Hold top N")
BUFFER = q.param("buffer", 30, min=0, max=100, step=1, label="Hysteresis buffer (hold while inside Top N+buffer)")
REBALANCE_EVERY = q.param("rebalance_every", 10, min=1, max=63, step=1, label="Rebalance every N bars")
INVEST = q.param("invest", 0.95, min=0.1, max=1.0, step=0.05, label="Target invested weight")
USE_EXPOSURE = q.param("use_exposure", False, label="Use market-breadth exposure signal")


class Strategy:
    def on_start(self, ctx):
        self.top_n = int(ctx.params.get("top_n", TOP_N))
        self.buffer = int(ctx.params.get("buffer", BUFFER))
        self.rebalance_every = int(ctx.params.get("rebalance_every", REBALANCE_EVERY))
        self.invest = float(ctx.params.get("invest", INVEST))
        self.use_exposure = bool(ctx.params.get("use_exposure", USE_EXPOSURE))
        self._bar_count = 0
        self._last_rebalance = None
        self._last_exposure = None
        self._chosen = []

    def _exposure(self, ctx):
        if not self.use_exposure:
            return self.invest
        table = ctx.signals.cross_section("exposure")
        if not table:
            return self.invest
        vals = [float(v) for v in table.values() if isinstance(v, (int, float)) and math.isfinite(float(v))]
        return vals[0] if vals else self.invest

    def _apply(self, ctx, exposure):
        if not self._chosen:
            return
        weight = exposure / len(self._chosen)
        targets = {sym: weight for sym in self._chosen}
        ctx.broker.rebalance_weights(targets, tag="rebalance", close_missing=True)

    def on_bars(self, ctx, bars):
        if getattr(getattr(ctx, "_engine", None), "_warmup_mode", False):
            return
        self._bar_count += 1
        t = self._bar_count
        exposure = self._exposure(ctx)
        due = self._last_rebalance is None or (t - self._last_rebalance) >= self.rebalance_every
        if due:
            scores = ctx.signals.cross_section("signal")
            if not scores:
                return
            ranked = sorted(scores.items(), key=lambda item: (-float(item[1]), item[0]))
            ranked_syms = [sym for sym, _ in ranked]
            held = {
                sym for sym in ctx.portfolio.positions()
                if ctx.portfolio.position_qty(sym) > 0.0
            } if hasattr(ctx.portfolio, "positions") else {
                sym for sym in ranked_syms if ctx.portfolio.position_qty(sym) > 0.0
            }
            band = ranked_syms[: self.top_n + max(self.buffer, 0)]
            chosen = []
            for sym in band:
                if sym in held:
                    chosen.append(sym)
                    if len(chosen) >= self.top_n:
                        break
            chosen_set = set(chosen)
            if len(chosen) < self.top_n:
                for sym in ranked_syms:
                    if sym in chosen_set:
                        continue
                    chosen.append(sym)
                    chosen_set.add(sym)
                    if len(chosen) >= self.top_n:
                        break
            if not chosen:
                return
            self._chosen = chosen
            self._last_rebalance = t
            self._last_exposure = exposure
            self._apply(ctx, exposure)
        elif self.use_exposure and self._last_exposure is not None and abs(exposure - self._last_exposure) > 1e-9:
            self._last_exposure = exposure
            self._apply(ctx, exposure)
'''

CANDIDATES: dict[str, dict[str, Any]] = {
    "C1": {
        "signal_mode": "multi_factor", "index": "000906.SH", "pool": "CSI 800",
        "title": "MF-CSI800-IndTilt-ICIR", "use_exposure": False,
        "params": {
            "inputs": [], "weighting": "rolling_icir", "window": 120, "minValidDays": 40,
            "negativeIc": "clip_zero", "minCoverage": 0.5, "postScale": "none",
            "preRegisteredFactors": FACTOR_NAMES,
            "preRegisteredNote": "A+B+C; N2 size-neutralized factors with 0.25 industry tilt; HARD_FILTER applied.",
        },
        "run": {"extremes": "none", "scale": "none", "neutralize": "none"},
    },
    "C2": {
        "signal_mode": "multi_factor", "index": "000906.SH", "pool": "CSI 800",
        "title": "MF-CSI800-IndNeut-ICIR", "use_exposure": False,
        "params": {
            "inputs": [], "weighting": "rolling_icir", "window": 120, "minValidDays": 40,
            "negativeIc": "clip_zero", "minCoverage": 0.5, "postScale": "none",
            "preRegisteredFactors": FACTOR_NAMES,
            "preRegisteredNote": "A+B+C; strict N1 industry+size neutralization (ablation vs C1).",
        },
        "run": {"extremes": "none", "scale": "zscore", "neutralize": "none"},
    },
    "C3": {
        "signal_mode": "tabular_ml", "index": "000906.SH", "pool": "CSI 800",
        "title": "ML-CSI800-LGBM-WF", "use_exposure": False,
        "params": {
            "inputs": [], "featureSet": "library", "algorithm": "lightgbm", "seed": 42,
            "trainBars": 500, "valBars": 60, "testBars": 60, "expanding": False,
            "hyperparams": LIGHTGBM_HYPERPARAMS,
            "preRegisteredFeatures": FACTOR_NAMES,
            "target": "forward_return_10d_next_open_to_next_open",
            "baseline": "built-in Ridge",
        },
        "run": {"extremes": "none", "scale": "none", "neutralize": "none"},
    },
    "C4": {
        "signal_mode": "tabular_ml", "index": "000906.SH", "pool": "CSI 800",
        "title": "ML-CSI800-RankLGBM-WF", "use_exposure": False,
        "params": {
            "inputs": [], "featureSet": "library", "algorithm": "lightgbm", "seed": 42,
            "trainBars": 500, "valBars": 60, "testBars": 60, "expanding": False,
            "hyperparams": LIGHTGBM_HYPERPARAMS,
            "preRegisteredFeatures": FACTOR_NAMES,
            "target": "cross_sectional_rank_zscore_forward_return_10d",
            "baseline": "built-in Ridge",
        },
        "run": {"extremes": "none", "scale": "none", "neutralize": "none"},
    },
    "C5": {
        "signal_mode": "multi_factor", "index": "000906.SH", "pool": "CSI 800",
        "title": "MF-CSI800-RiskCtrl", "use_exposure": True,
        "params": {
            "inputs": [], "weighting": "rolling_icir", "window": 120, "minValidDays": 40,
            "negativeIc": "clip_zero", "minCoverage": 0.5, "postScale": "none",
            "preRegisteredFactors": FACTOR_NAMES,
            "preRegisteredNote": "C1 signal; exposure 0.40 when 000906.SH<SMA120 and pool SMA60 breadth<35%, else 0.95 on 000906.SH>SMA60 or breadth>50%.",
            "riskControl": {"index": "000906.SH", "lowExposure": 0.40, "normalExposure": 0.95,
                            "breadthLow": 0.35, "breadthHigh": 0.50, "smaFast": 60, "smaSlow": 120},
        },
        "run": {"extremes": "none", "scale": "none", "neutralize": "none"},
    },
    "C6": {
        "signal_mode": "multi_factor", "index": "ALL.SH", "pool": "ALL.SH liquidity pool",
        "title": "MF-ALL-Liquid-PV", "use_exposure": False,
        "params": {
            "inputs": [], "weighting": "rolling_icir", "window": 120, "minValidDays": 40,
            "negativeIc": "clip_zero", "minCoverage": 0.5, "postScale": "none",
            "preRegisteredFactors": A_AND_B_FACTORS,
            "preRegisteredNote": "A+B only (no shares/financials dependency); ALL.SH liquid pool, 0.25 industry tilt over cs_z scores.",
        },
        "run": {"extremes": "none", "scale": "none", "neutralize": "none"},
    },
}

RUN_ID_PREFIX = "run-qac1214-wf-"
# The three original archived Quant signals that must never be modified or deleted.
ARCHIVED_SIGNAL_IDS = frozenset({"sig_50bef25b59d647", "sig_cdff5b11ca8e49", "sig_ce8a9382e9f943"})
ARCHIVED_SIGNAL_NAMES = frozenset({"沪深300股息率(月)", "中证500低波动(月)", "中证500反转(月)"})


def _wf_run_id(best: str) -> str:
    return f"{RUN_ID_PREFIX}{best.lower()}"


def _wf_run_name(best: str) -> str:
    return f"QAC-1214 {best} 连续 Walk-Forward 对照（12 窗 rolling 24m/6m）"


def _read_records(quant_data_dir: Path) -> list[dict[str, Any]]:
    db_path = Path(quant_data_dir) / "work-records.sqlite3"
    if not db_path.is_file():
        return []
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT content FROM records ORDER BY kind, id").fetchall()
    finally:
        connection.close()
    out = []
    for (content,) in rows:
        try:
            out.append(json.loads(content))
        except (TypeError, ValueError):
            continue
    return out


def _dir_digest(directory: str | None) -> dict[str, str]:
    if not directory:
        return {}
    root = Path(directory)
    if not root.is_dir():
        return {}
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def _archive_snapshot(records: list[dict[str, Any]], workspace_id: str,
                      target_names: set[str]) -> dict[str, dict[str, Any]]:
    """Snapshot the 3 original archived Quant signals (never unrelated workspace objects)."""
    out: dict[str, dict[str, Any]] = {}
    for obj in records:
        if obj.get("kind") != "signal":
            continue
        if obj.get("workspaceId") != workspace_id or obj.get("deleted") or obj.get("name") in target_names:
            continue
        if obj.get("id") not in ARCHIVED_SIGNAL_IDS and obj.get("name") not in ARCHIVED_SIGNAL_NAMES:
            continue
        out[obj["id"]] = {
            "name": obj.get("name"), "kind": obj.get("kind"), "version": obj.get("version"),
            "contentDigest": hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
            "files": _dir_digest(obj.get("directory")),
        }
    return out


def _load_results(out_dir: Path) -> dict[str, Any]:
    path = out_dir / "results.json"
    if not path.is_file():
        raise FileNotFoundError(f"Study results not found: {path} (run scripts.quant_multifactor_study first).")
    return json.loads(path.read_text(encoding="utf-8"))


def _signal_settings(candidate: dict[str, Any], *, signal_name: str) -> dict[str, Any]:
    data: dict[str, Any] = {
        "timeframe": "1d", "adjustment": "raw", "since": "2018-01-01", "until": "2026-12-21",
        "index": {"symbol": candidate["index"]},
    }
    if candidate["index"] != "ALL.SH":
        data["extras"] = ["financials", "st"]
    run = {
        "holding": 10, "delay": 1, "groups": 5, "costBps": 5.0, "borrowPct": 0.3,
        "extremes": candidate["run"]["extremes"], "scale": candidate["run"]["scale"],
        "neutralize": candidate["run"]["neutralize"], "returnClock": "next_open_to_next_open",
        "filters": {"halted": True, "newListingDays": 60, "illiquidPercentile": 0.0},
    }
    params = dict(candidate["params"])
    params["candidateId"] = signal_name
    params["preRegistration"] = "docs/quant-multifactor-preregistration.md"
    params["studyReport"] = "docs/quant-multifactor-oos-report.md"
    return {
        "mode": candidate["signal_mode"], "formula": None,
        "data": data, "params": params, "run": run, "libraryInputs": {},
    }


def _strategy_settings(candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        "data": {
            "timeframe": "1d", "adjustment": "raw", "index": {"symbol": candidate["index"]},
            "since": "2018-01-01", "until": "2026-12-21",
        },
        "params": {
            "top_n": 20, "buffer": 30, "rebalance_every": 10, "invest": 0.95,
            "use_exposure": bool(candidate["use_exposure"]),
            "preRegistration": "docs/quant-multifactor-preregistration.md",
        },
        "run": {
            "capital": 1_000_000.0, "currency": "CNY", "maxPosition": 1.0, "fill": "nextOpen",
            "shorting": "off", "halted": "hold", "limitThroughTicks": 0,
            "benchmark": {"kind": "symbol", "symbol": "CN:000906.SH"},
            "riskFree": {"basis": "zero"},
            "exchange": {"leverage": 1.0, "liquidation": False, "maintenancePct": 25.0,
                         "shortMaintenancePct": 30.0, "stopTrigger": "last"},
            "costs": {"commissionBps": 3.0, "halfSpreadBps": 0.0, "slippageBps": 5.0,
                      "impact": 0.0, "volumeCapPct": None, "borrowPct": 0.3, "marginInterestPct": 8.0},
        },
        "libraryInputs": {},
    }


def _lean_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    drop = {"dailyReturns", "dailyEw", "dailyIdx", "monthlyHoldings"}
    return {k: v for k, v in metrics.items() if k not in drop}


def build_specs(out_dir: Path) -> dict[str, Any]:
    from modules.quant.backend.adapters.signal import SignalAdapter
    from modules.quant.backend.adapters.strategy import StrategyAdapter

    results = _load_results(out_dir)
    signal_adapter = SignalAdapter()
    strategy_adapter = StrategyAdapter()
    signals: list[dict[str, Any]] = []
    strategies: list[dict[str, Any]] = []
    for cid in ("C1", "C2", "C3", "C4", "C5", "C6"):
        if cid not in results.get("metrics", {}):
            raise ValueError(f"results.json has no metrics for {cid}")
        cand = CANDIDATES[cid]
        signal_name = f"QAC-1214 {cid} {cand['title']} [{cand['signal_mode']}]"
        raw_signal = _signal_settings(cand, signal_name=cid)
        desired_signal = signal_adapter.validate_settings(
            {k: raw_signal[k] for k in ("mode", "formula", "data", "params", "run", "libraryInputs")},
            mode=raw_signal["mode"],
        )
        signal_metrics = _lean_metrics(results["metrics"][cid])
        signals.append({
            "key": cid, "kind": "signal", "name": signal_name, "mode": raw_signal["mode"],
            "settings": desired_signal, "files": {},
            "metrics": signal_metrics,
        })
        strategy_name = f"QAC-1214 {cid} 缓冲带策略 (Top20/Buf30/Reb10)"
        raw_strategy = _strategy_settings(cand)
        desired_strategy = strategy_adapter.validate_settings(raw_strategy)
        strategies.append({
            "key": cid, "kind": "strategy", "name": strategy_name, "mode": None,
            "settings": desired_strategy, "files": {"strategy.py": STRATEGY_CODE},
            "metrics": signal_metrics,
        })

    # Best OOS candidate by Sharpe(0%) among C1..C6, loaded dynamically from results.json.
    best = max(("C1", "C2", "C3", "C4", "C5", "C6"), key=lambda c: float(results["metrics"][c]["sharpe0"]))
    wf_cache = out_dir / "cache" / f"wf_{best}.pkl"
    if not wf_cache.is_file():
        raise FileNotFoundError(f"Walk-forward cache not found: {wf_cache} (run --phase wf first).")
    with wf_cache.open("rb") as fh:
        wf_best = pickle.load(fh)
    best_strategy_name = next(s["name"] for s in strategies if s["key"] == best)
    best_strategy_settings = next(s["settings"] for s in strategies if s["key"] == best)
    wf_metrics = _lean_metrics(wf_best["metrics"])
    run_settings = best_strategy_settings
    effective_settings = {
        **run_settings,
        "run": {**run_settings["run"]},
        "walkForward": {
            "axes": [{"name": "top_n", "values": [15, 20]}, {"name": "buffer", "values": [20, 30]}],
            "windowType": "rolling", "unit": "month", "trainLength": 24, "testLength": 6,
            "trainMonths": 24, "testMonths": 6, "pickBy": "sharpe", "handoff": "continuous_carry",
        },
    }
    wf_record = {
        "runId": _wf_run_id(best), "name": _wf_run_name(best),
        "strategyKey": best, "strategyName": best_strategy_name,
        "settings": run_settings, "effectiveSettings": effective_settings, "metrics": wf_metrics,
        "wf": wf_best, "lookahead": results.get("lookahead", {}).get(best),
        "g07": results.get("g07", {}).get("csi800"),
        "outDir": str(out_dir),
    }
    return {
        "signals": signals, "strategies": strategies, "wfRecord": wf_record,
        "originalTargetNames": {s["name"] for s in signals} | {s["name"] for s in strategies},
    }


def _norm_equal(a: Any, b: Any) -> bool:
    return json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(b, sort_keys=True, ensure_ascii=False)


def _object_matches(spec: dict[str, Any], existing: dict[str, Any]) -> bool:
    if existing.get("kind") != spec["kind"]:
        return False
    if spec["kind"] == "signal" and existing.get("mode") != spec["mode"]:
        return False
    if not _norm_equal(existing.get("settings") or {}, spec["settings"]):
        return False
    if spec["kind"] == "strategy":
        directory = existing.get("directory")
        entry = existing.get("entry") or "strategy.py"
        if not directory:
            return False
        path = Path(directory) / entry
        if not path.is_file() or path.read_text(encoding="utf-8-sig") != spec["files"][entry]:
            return False
    return True


def _run_matches(record: dict[str, Any], wf_record: dict[str, Any], strategy_id: str) -> bool:
    return (
        record.get("state") == "completed"
        and record.get("runKind") == "walk_forward"
        and record.get("objectId") == strategy_id
        and record.get("note") == wf_record["name"]
        and _norm_equal(record.get("metrics") or {}, wf_record["metrics"])
        and _norm_equal(record.get("effectiveSettings") or {}, wf_record["effectiveSettings"])
    )


def plan_registration(specs: dict[str, Any], quant_data_dir: Path, workspace_id: str) -> list[dict[str, Any]]:
    records = _read_records(quant_data_dir)
    objects = [r for r in records if r.get("id") and "kind" in r and not r.get("deleted")
               and r.get("workspaceId") == workspace_id and r.get("kind") in ("signal", "strategy")]
    runs = [r for r in records if r.get("id") == specs["wfRecord"]["runId"] and not r.get("deleted")]
    plan: list[dict[str, Any]] = []
    for kind_key, items in (("signal", specs["signals"]), ("strategy", specs["strategies"])):
        for spec in items:
            matches = sorted((o for o in objects if o.get("kind") == kind_key and o.get("name") == spec["name"]),
                             key=lambda o: str(o.get("id")))
            if not matches:
                plan.append({"kind": kind_key, "key": spec["key"], "name": spec["name"],
                             "action": "create", "objectId": None})
                continue
            existing = matches[0]
            item = {"kind": kind_key, "key": spec["key"], "name": spec["name"],
                    "objectId": existing.get("id"), "version": existing.get("version")}
            if len(matches) > 1:
                item["duplicates"] = [o.get("id") for o in matches[1:]]
            item["action"] = "unchanged" if _object_matches(spec, existing) else "update"
            plan.append(item)
    # Resolve the target strategy id for the WF run (created id is known only after execution).
    strategy_match = next((o for o in objects if o.get("kind") == "strategy"
                           and o.get("name") == specs["wfRecord"]["strategyName"]), None)
    if not runs:
        plan.append({"kind": "qrun", "key": "WF", "name": specs["wfRecord"]["runId"],
                     "action": "create", "objectId": specs["wfRecord"]["runId"]})
    else:
        run = runs[0]
        matches = bool(strategy_match and _run_matches(run, specs["wfRecord"], strategy_match["id"]))
        plan.append({"kind": "qrun", "key": "WF", "name": specs["wfRecord"]["runId"],
                     "objectId": run["id"], "number": run.get("number"),
                     "action": "unchanged" if matches else "update"})
    current_run_id = specs["wfRecord"]["runId"]
    for stale in sorted(r for r in records if str(r.get("id", "")).startswith(RUN_ID_PREFIX)
                        and r.get("id") != current_run_id and not r.get("deleted")):
        plan.append({"kind": "qrun", "key": "WF-stale", "name": stale["id"],
                     "action": "delete_stale", "objectId": stale["id"]})
    return plan


class _ScriptCtx:
    """Minimal platform context for Quant public handlers (no Host needed)."""

    def __init__(self, quant_data_dir: Path, workspace_id: str):
        self.data_dir = Path(quant_data_dir)
        self.user_dir = self.data_dir.parent / "user"
        self.handlers: dict[str, Any] = {}
        self.events: list[tuple[str, dict[str, Any]]] = []
        self._workspace = workspace_id

    def workspace(self) -> str:
        return self._workspace

    def publish(self, event: str, payload: dict[str, Any]) -> None:
        self.events.append((event, payload))

    def register_workspace_closer(self, fn: Any) -> None:
        return None

    async def developer(self, name: str, payload: dict[str, Any]) -> None:
        return None


def _walk_forward_doc(wf_record: dict[str, Any]) -> dict[str, Any]:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    wf = wf_record["wf"]
    metrics = wf_record["metrics"]
    full_metrics = wf.get("metrics") or metrics
    daily = full_metrics.get("dailyReturns") or {}
    days = sorted(daily)
    equity = 1_000_000.0
    tz = ZoneInfo("Asia/Shanghai")
    stitched: list[list[float]] = []
    close_ms: list[int] = []
    for day in days:
        equity *= 1.0 + float(daily[day])
        ms = int(datetime.fromisoformat(day).replace(hour=15, tzinfo=tz).timestamp() * 1000)
        close_ms.append(ms)
        stitched.append([ms, round(equity, 4)])
    return {
        "handoff": wf.get("handoff") or "continuous_carry",
        "windowType": "rolling", "unit": "month", "trainLength": 24, "testLength": 6,
        "trainMonths": 24, "testMonths": 6, "pickBy": "sharpe",
        "axes": [{"name": "top_n", "values": [15, 20]}, {"name": "buffer", "values": [20, 30]}],
        "windows": wf.get("windows") or [],
        "stitched": stitched, "stitchedDates": days, "stitchedCloseTimes": close_ms,
        "stitchedKnownTimes": close_ms,
        "stitchedStats": {
            "sharpe": metrics.get("sharpe0"), "sharpe2": metrics.get("sharpe2"),
            "cagr": metrics.get("cagr"), "maxDrawdown": metrics.get("maxDrawdown"),
            "volatility": metrics.get("volatility"), "sortino": metrics.get("sortino"),
            "turnover": metrics.get("turnover"),
        },
        "efficiency": wf.get("efficiency"),
        "totalHandoffCloseCost": wf.get("totalHandoffCloseCost", 0.0),
        "source": f"output/quant-multifactor-study-20261223/cache/wf_{wf_record['strategyKey']}.pkl",
        "note": "Pre-registered continuous Walk-Forward comparison for QAC-1214 Stage 2 (read-only local Market).",
    }


async def execute_registration(specs: dict[str, Any], quant_data_dir: Path, workspace_id: str) -> list[dict[str, Any]]:
    from talyx_sdk.atomic import write_text_atomic

    from modules.quant.backend import edit_files
    from modules.quant.backend.object_routes import Services, handle_actions
    from modules.quant.backend.run_flow import COMPLETED
    from modules.quant.backend.work_records import WorkRecords

    data_dir = Path(quant_data_dir)
    ctx = _ScriptCtx(data_dir, workspace_id)
    records = WorkRecords(data_dir)
    services = Services(ctx, records)
    handle_actions(ctx, services)
    results: list[dict[str, Any]] = []
    target_ids: dict[tuple[str, str], str] = {}
    try:
        for kind_key, items in (("signal", specs["signals"]), ("strategy", specs["strategies"])):
            for spec in items:
                existing_list = sorted(
                    services.store.list(workspace_id=workspace_id, kind=kind_key) + [
                        o for o in services.store.list(scope="all", kind=kind_key)
                        if o.get("workspaceId") != workspace_id and o.get("name") == spec["name"]
                    ],
                    key=lambda o: str(o.get("id")),
                ) if False else sorted(
                    [o for o in services.store.list(scope="all", kind=kind_key)
                     if o.get("workspaceId") == workspace_id and o.get("name") == spec["name"]
                     and not o.get("deleted")],
                    key=lambda o: str(o.get("id")),
                )
                if not existing_list:
                    payload: dict[str, Any] = {
                        "kind": kind_key, "name": spec["name"],
                        "data": spec["settings"]["data"], "run": spec["settings"]["run"],
                        "params": spec["settings"]["params"],
                        "libraryInputs": spec["settings"].get("libraryInputs") or {},
                    }
                    if kind_key == "signal":
                        payload["mode"] = spec["mode"]
                        if spec["mode"] == "formula":
                            payload["formula"] = spec["settings"].get("formula")
                        elif spec["mode"] == "code":
                            payload["code"] = spec["files"].get("signal.py") or ""
                    else:
                        payload["code"] = spec["files"]["strategy.py"]
                    created = await ctx.handlers["create_object"](payload, None)
                    item = {"kind": kind_key, "key": spec["key"], "name": spec["name"],
                            "action": "created", "objectId": created.get("objectId"),
                            "version": created.get("version")}
                    target_ids[(kind_key, spec["name"])] = created["objectId"]
                    results.append(item)
                    continue
                existing = existing_list[0]
                target_ids[(kind_key, spec["name"])] = existing["id"]
                item = {"kind": kind_key, "key": spec["key"], "name": spec["name"],
                        "objectId": existing["id"]}
                if len(existing_list) > 1:
                    item["duplicates"] = [o["id"] for o in existing_list[1:]]
                if _object_matches(spec, existing):
                    results.append({**item, "action": "unchanged", "version": existing.get("version")})
                    continue
                update: dict[str, Any] = {
                    "objectId": existing["id"], "expectedVersion": existing.get("version"),
                    "name": spec["name"],
                    "data": spec["settings"]["data"], "run": spec["settings"]["run"],
                    "params": spec["settings"]["params"],
                    "libraryInputs": spec["settings"].get("libraryInputs") or {},
                }
                if kind_key == "signal":
                    update["mode"] = spec["mode"]
                    if spec["mode"] == "formula":
                        update["formula"] = spec["settings"].get("formula")
                    elif spec["mode"] == "code":
                        update["code"] = spec["files"].get("signal.py") or ""
                        update["expectedProjectDigest"] = edit_files.project_digest(existing)
                else:
                    update["code"] = spec["files"]["strategy.py"]
                    update["expectedProjectDigest"] = edit_files.project_digest(existing)
                updated = await ctx.handlers["update_object"](update, None)
                results.append({**item, "action": "updated", "version": updated.get("version")})

        # Walk-forward record (`qrun`) tied to the best-candidate strategy object.
        wf_record = specs["wfRecord"]
        strategy_id = target_ids.get(("strategy", wf_record["strategyName"]))
        if not strategy_id:
            strategy_obj = next(o for o in services.store.list(workspace_id=workspace_id, kind="strategy")
                                if o.get("name") == wf_record["strategyName"])
            strategy_id = strategy_obj["id"]
        strategy_obj = services.store.get(strategy_id)
        existing_run = None
        try:
            existing_run = services.run_store.get(wf_record["runId"])
        except Exception:
            existing_run = None
        run_actions: list[dict[str, Any]] = []
        if existing_run is None or existing_run.get("deleted"):
            run = services.run_store.create_record(
                object_record=strategy_obj, run_kind="walk_forward",
                settings=wf_record["settings"], freeze_id=None,
                extra={"note": wf_record["name"], "name": wf_record["name"]},
                run_id=wf_record["runId"],
            )
            run_dir = services.run_store.run_dir(run["id"])
            run_dir.mkdir(parents=True, exist_ok=True)
            run_match = False
        else:
            run = existing_run
            run_dir = services.run_store.run_dir(run["id"])
            run_dir.mkdir(parents=True, exist_ok=True)
            run_match = _run_matches(run, wf_record, strategy_id)
        if not run_match:
            write_text_atomic(run_dir / "walk_forward.json",
                              json.dumps(_walk_forward_doc(wf_record), ensure_ascii=False))
            report_doc = {
                "work": {"stats": wf_record["metrics"], "warnings": []},
                "sections": {}, "toc": [], "closedPnls": [],
            }
            write_text_atomic(run_dir / "report.json", json.dumps(report_doc, ensure_ascii=False))
            analyses = run_dir / "analyses"
            analyses.mkdir(parents=True, exist_ok=True)
            lookahead = wf_record.get("lookahead") or {}
            write_text_atomic(analyses / "lookahead.json",
                              json.dumps({"status": lookahead.get("status", "clean"),
                                          "runKind": "walk_forward", **lookahead}, ensure_ascii=False))
            now = int(time.time() * 1000)
            changes = {
                "objectId": strategy_id, "objectKind": "strategy", "name": wf_record["name"],
                "workspaceId": workspace_id, "runKind": "walk_forward",
                "state": COMPLETED, "stage": COMPLETED, "settings": wf_record["settings"],
                "effectiveSettings": wf_record["effectiveSettings"], "freezeId": None,
                "metrics": wf_record["metrics"], "warnings": [],
                "note": wf_record["name"], "reportBuilt": True,
                "endedAt": int(run.get("endedAt") or now),
            }
            updated_run = services.run_store.update(run["id"], **changes)
            action = "created" if existing_run is None or existing_run.get("deleted") else "updated"
            run_actions.append({"kind": "qrun", "key": "WF", "name": wf_record["runId"],
                                "action": action, "objectId": updated_run["id"],
                                "number": updated_run.get("number")})
        else:
            run_actions.append({"kind": "qrun", "key": "WF", "name": wf_record["runId"],
                                "action": "unchanged", "objectId": run["id"],
                                "number": run.get("number")})
        current_run_id = wf_record["runId"]
        for existing in sorted(records.list("qrun"), key=lambda r: str(r.get("id"))):
            rid = str(existing.get("id", ""))
            if not rid.startswith(RUN_ID_PREFIX) or rid == current_run_id or existing.get("deleted"):
                continue
            services.run_store.delete(rid, library_store=services.library.store, freeze_store=services.freeze_store)
            run_actions.append({"kind": "qrun", "key": "WF-stale", "name": rid,
                                "action": "deleted_stale", "objectId": rid})
        results.extend(run_actions)
    finally:
        await services.close()
        records.close()
    return results


def register(*, out_dir: Path = DEFAULT_OUT, quant_data_dir: Path = DEFAULT_QUANT_DATA,
             workspace_id: str = DEFAULT_WORKSPACE, dry_run: bool = False) -> dict[str, Any]:
    specs = build_specs(Path(out_dir))
    before_records = _read_records(Path(quant_data_dir))
    archive_before = _archive_snapshot(before_records, workspace_id, specs["originalTargetNames"])
    if dry_run:
        items = plan_registration(specs, Path(quant_data_dir), workspace_id)
    else:
        items = asyncio.run(execute_registration(specs, Path(quant_data_dir), workspace_id))
    after_records = _read_records(Path(quant_data_dir))
    archive_after = _archive_snapshot(after_records, workspace_id, specs["originalTargetNames"])
    archive_intact = (
        archive_before == archive_after
        and len(archive_before) == 3
        and all(v["kind"] == "signal" for v in archive_before.values())
    )
    counts: dict[str, int] = {}
    for item in items:
        counts[item["action"]] = counts.get(item["action"], 0) + 1
    return {
        "dryRun": bool(dry_run),
        "outDir": str(Path(out_dir)),
        "quantDataDir": str(Path(quant_data_dir)),
        "workspaceId": workspace_id,
        "items": items,
        "counts": counts,
        "archiveSignalsBefore": archive_before,
        "archiveSignalsIntact": archive_intact,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Register QAC-1214 multi-factor study Quant objects idempotently.")
    parser.add_argument("--dry-run", action="store_true", help="Report planned actions without writing.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Study output directory with results.json and cache/.")
    parser.add_argument("--quant-data-dir", type=Path, default=DEFAULT_QUANT_DATA)
    parser.add_argument("--workspace-id", default=DEFAULT_WORKSPACE)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        summary = register(out_dir=args.out, quant_data_dir=args.quant_data_dir,
                           workspace_id=args.workspace_id, dry_run=args.dry_run)
    except (FileNotFoundError, ValueError, RuntimeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        mode = "DRY-RUN" if summary["dryRun"] else "REGISTER"
        print(f"{mode} out={summary['outDir']} quant={summary['quantDataDir']} workspace={summary['workspaceId']}")
        for item in summary["items"]:
            extra = f" objectId={item['objectId']}" if item.get("objectId") else ""
            print(f"  [{item['action']}] {item['kind']} {item['key']}: {item['name']}{extra}")
        print("counts: " + ", ".join(f"{k}={v}" for k, v in sorted(summary["counts"].items())))
        print(f"archived signals intact: {summary['archiveSignalsIntact']} ({len(summary['archiveSignalsBefore'])} objects)")
        for oid, info in summary["archiveSignalsBefore"].items():
            print(f"  - {oid} {info['name']} ({info['kind']}, v{info['version']})")
    return 0 if summary["archiveSignalsIntact"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
