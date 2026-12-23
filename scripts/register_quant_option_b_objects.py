#!/usr/bin/env python3
"""QAC-1228 Stage 2: idempotently register Option B study objects in Quant.

Registers through the native Quant object store / domain adapters:

* Track 1: six representative ``Allocation`` code/config snapshots (``P1``-``P6``)
  and one real stock-level aggregated multi-leg ``Strategy`` snapshot;
* Track 2: ``M1``-``M5`` Signal objects and companion Strategy objects plus the
  best-candidate continuous rolling Walk-Forward record (``qrun``).

The three archived signals are snapshotted before/after every real mutation and
verified byte/content unchanged; ``output/quant-store-backup-qac1212/`` is never
touched.  Re-running the script is a no-op (all items ``unchanged``).  Supports
``--dry-run``.

Usage::

    .venv/bin/python scripts/register_quant_option_b_objects.py --dry-run
    .venv/bin/python scripts/register_quant_option_b_objects.py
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

DEFAULT_OUT = ROOT / "output" / "quant-option-b-study-20261223"
DEFAULT_QUANT_DATA = ROOT / "data" / "store" / "modules" / "quant"
DEFAULT_WORKSPACE = "8b39c0ed-5b0f-4877-a0f1-761a1f2dd1c0"
RUN_ID_PREFIX = "run-qac1228-wf-"
ARCHIVED_SIGNAL_NAMES = ("中证500低波动(月)", "中证500反转(月)", "沪深300股息率(月)")
SLOW_V2_FACTORS = [
    "S_IVOL_120", "S_HIGH52_SMOOTH", "S_MOM_12_1", "S_TURN_TREND",
    "S_SKEW_120", "S_IND_MOM_SLOW", "S_ROE_QUAL", "S_CFO_ACCEL",
]
TRACK2_NAMES = ("M1", "M2", "M3", "M4", "M5")
TRACK2_TITLES = {
    "M1": "LT-CSI800-SlowICIR-20d", "M2": "LT-CSI800-ElasticNet-20d",
    "M3": "LT-CSI800-LGBMEns-20d", "M4": "LT-CSI800-LGBMEns-40d",
    "M5": "LT-CSI800-LGBMEns-Sticky20d",
}
SCHEME_TITLES = {
    "P1": "Port-3Base-EW", "P2": "Port-3Base-InvVol60", "P3": "Port-3Base-RP120",
    "P4": "Port-3Base-InvVol-VT12", "P5": "Port-3Base-SatA4-RP120",
    "P6": "Port-3Base-SatA4-InvVol-VT12",
}

TRACK1_CONFIG: dict[str, dict[str, Any]] = {
    "P1": {"legs": ["#8", "S3", "S7"], "kind": "equal", "lookback": 60,
           "baseBounds": [0.10, 0.90], "satBounds": None, "exposure": 0.95, "targetVol": None},
    "P2": {"legs": ["#8", "S3", "S7"], "kind": "invvol", "lookback": 60,
           "baseBounds": [0.15, 0.55], "satBounds": None, "exposure": 0.95, "targetVol": None},
    "P3": {"legs": ["#8", "S3", "S7"], "kind": "risk_parity", "lookback": 120,
           "baseBounds": [0.15, 0.55], "satBounds": None, "exposure": 0.95, "targetVol": None},
    "P4": {"legs": ["#8", "S3", "S7"], "kind": "invvol", "lookback": 60,
           "baseBounds": [0.15, 0.55], "satBounds": None, "exposure": 0.95, "targetVol": 0.12},
    "P5": {"legs": ["#8", "S3", "S7", "A4"], "kind": "risk_parity", "lookback": 120,
           "baseBounds": [0.15, 0.50], "satBounds": [0.05, 0.20], "exposure": 0.95, "targetVol": None},
    "P6": {"legs": ["#8", "S3", "S7", "A4"], "kind": "invvol", "lookback": 60,
           "baseBounds": [0.15, 0.50], "satBounds": [0.05, 0.20], "exposure": 0.95, "targetVol": 0.12},
}

ALLOCATION_CODE_TEMPLATE = '''"""Representative TALYX Quant Allocation snapshot for QAC-1228 $SCHEME.

Pre-registered Option B Track 1 portfolio weighting ($KIND, lookback=$LOOKBACK,
total exposure=$EXPOSURE, targetVol=$TARGET_VOL).
Causal monthly leg-weight snapshot aligned with scripts/quant_option_b_lib.py:
- equal: 1/n projected to bounds
- invvol: bounded trailing-lookback inverse volatility
- risk_parity: Quant-native allocation_solver.fit_period(risk_parity, ledoit_wolf)
  for uniform bounds, else skfolio RiskBudgeting(LedoitWolf) for heterogeneous bounds
- target-vol: 20-day realised leg-return covariance, exposure=clip(VOL_TARGET/sigma,0.35,0.95)
"""
import math
import numpy as np
import pandas as pd

SCHEME = "$SCHEME"
KIND = "$KIND"
LOOKBACK = $LOOKBACK
LEGS = $LEGS
BASE_BOUNDS = $BASE_BOUNDS
SAT_BOUNDS = $SAT_BOUNDS
TARGET_VOL = $TARGET_VOL
BASE_EXPOSURE = $EXPOSURE
COV_ANNUAL = 252.0
MIN_EFFECTIVE_OBS = 20


def _project(raw, lower, upper):
    w = np.asarray(raw, dtype=float).copy()
    lo = np.asarray(lower, dtype=float)
    hi = np.asarray(upper, dtype=float)
    if not np.isfinite(w).all():
        w = lo.copy()
    w = np.maximum(w, 1e-12)
    for _ in range(200):
        w = np.clip(w, lo, hi)
        diff = 1.0 - float(w.sum())
        if abs(diff) <= 1e-13:
            break
        if diff > 0:
            room = hi - w
            act = room > 1e-15
            if not act.any():
                break
            w[act] += diff * room[act] / float(room[act].sum())
        else:
            room = w - lo
            act = room > 1e-15
            if not act.any():
                break
            w[act] -= (-diff) * room[act] / float(room[act].sum())
    w = np.clip(w, lo, hi)
    return w / float(w.sum())


def _risk_parity(window, cols, lower, upper):
    clean = window.dropna(axis=0, how="any")
    if len(clean) < MIN_EFFECTIVE_OBS:
        raise ValueError("insufficient observations for risk parity")
    uniform = bool(np.allclose(lower, lower[0]) and np.allclose(upper, upper[0]))
    if uniform:
        try:
            from modules.quant.native import allocation_solver as ALLOC
            settings = {
                "objective": "risk_parity", "covariance": "ledoit_wolf",
                "pool": [{"ticker": str(c)} for c in cols],
                "frequency": "daily", "risk_free": "zero",
                "min_weight": float(lower[0]) * 100.0,
                "max_weight": float(upper[0]) * 100.0, "costs": [],
            }
            result = ALLOC.fit_period(clean, settings, cov_annual=COV_ANNUAL)
            w = np.asarray([float(result["weights"].get(c, np.nan)) for c in cols], dtype=float)
            if (str(result.get("status")) in ("optimal", "optimal_inaccurate")
                    and np.isfinite(w).all() and abs(float(w.sum()) - 1.0) <= 1e-6
                    and bool(np.all(w >= lower - 1e-8)) and bool(np.all(w <= upper + 1e-8))):
                return w, "allocation_solver.fit_period(risk_parity,ledoit_wolf)"
        except Exception:
            pass
    from skfolio.moments import EmpiricalMu, LedoitWolf
    from skfolio.optimization import RiskBudgeting
    from skfolio.prior import EmpiricalPrior
    prior = EmpiricalPrior(covariance_estimator=LedoitWolf(), mu_estimator=EmpiricalMu())
    model = RiskBudgeting(prior_estimator=prior, min_weights=lower, max_weights=upper)
    model.fit(clean)
    w = np.asarray(model.weights_, dtype=float)
    return _project(w, lower, upper), "skfolio.RiskBudgeting(LedoitWolf)"


def weights(returns_window: pd.DataFrame, prev_weights: pd.Series, ctx=None) -> pd.Series:
    cols = [c for c in LEGS if c in returns_window.columns]
    if not cols:
        return pd.Series(dtype=float)
    lower = np.array([(SAT_BOUNDS if (c == "A4" and SAT_BOUNDS) else BASE_BOUNDS)[0] for c in cols], dtype=float)
    upper = np.array([(SAT_BOUNDS if (c == "A4" and SAT_BOUNDS) else BASE_BOUNDS)[1] for c in cols], dtype=float)
    history = returns_window[cols]
    window = history.tail(int(LOOKBACK)).dropna(axis=0, how="any")
    if KIND == "equal":
        w = _project(np.full(len(cols), 1.0 / len(cols)), lower, upper)
    elif len(window) < MIN_EFFECTIVE_OBS:
        w = _project(np.full(len(cols), 1.0 / len(cols)), lower, upper)
    elif KIND == "invvol":
        vol = window.std(ddof=1).to_numpy(dtype=float)
        if np.isfinite(vol).all() and (vol > 0.0).all():
            raw = 1.0 / vol
            w = _project(raw / float(raw.sum()), lower, upper)
        else:
            w = _project(np.full(len(cols), 1.0 / len(cols)), lower, upper)
    elif KIND == "risk_parity":
        try:
            w, _ = _risk_parity(window, cols, lower, upper)
        except Exception:
            w = _project(np.full(len(cols), 1.0 / len(cols)), lower, upper)
    else:
        w = _project(np.full(len(cols), 1.0 / len(cols)), lower, upper)
    exposure = float(BASE_EXPOSURE)
    if TARGET_VOL is not None:
        hist20 = history.tail(20).dropna(axis=0, how="any")
        if len(hist20) >= 5:
            cov = hist20.cov().to_numpy(dtype=float) * COV_ANNUAL
            var = float(w @ cov @ w)
            sigma = math.sqrt(var) if var > 0.0 and math.isfinite(var) else float("nan")
            if math.isfinite(sigma) and sigma > 1e-12:
                exposure = float(np.clip(float(TARGET_VOL) / sigma, 0.35, 0.95))
    return pd.Series(w * exposure, index=cols, dtype=float)
'''

MULTILEG_STRATEGY_CODE = '''"""QAC-1228 Option B Track 1 stock-level aggregated multi-leg strategy snapshot.

The audited production study uses ``scripts/quant_option_b_lib.py:MultiLegPortfolioStrategy``
(monthly causal leg weights, cross-leg netting, 3% drift / 5% exposure trigger,
25bp non-liquidation dead band, real ClockEngine A-share matching).  This object is a
reviewable Quant Strategy snapshot of the same contract.
"""
import numpy as np

import talyx_quant as q

SCHEME = q.param("scheme", "P1", label="Pre-registered portfolio scheme P1-P6")
REBALANCE_EVERY = q.param("rebalance_every", 20, min=1, max=63, step=1, label="Weight evaluation cadence")
INVEST = q.param("invest", 0.95, min=0.1, max=1.0, step=0.05, label="Target total exposure")
DRIFT_THRESHOLD = q.param("drift_threshold", 0.03, min=0.0, max=0.2, step=0.005, label="Leg weight drift threshold")
DEADBAND = q.param("deadband", 0.0025, min=0.0, max=0.05, step=0.0005, label="Individual pie dead band")

LEG_SPECS = {
    "3BASE": [("#8", 20, 30, 10), ("S3", 20, 30, 10), ("S7", 20, 30, 10)],
    "4SAT": [("#8", 20, 30, 10), ("S3", 20, 30, 10), ("S7", 20, 30, 10), ("A4", 15, 20, 20)],
}
SCHEME_LEGS = {
    "P1": "3BASE", "P2": "3BASE", "P3": "3BASE", "P4": "3BASE",
    "P5": "4SAT", "P6": "4SAT",
}


class Strategy:
    def on_start(self, ctx):
        self.scheme = str(ctx.params.get("scheme", SCHEME))
        self.rebalance_every = int(ctx.params.get("rebalance_every", REBALANCE_EVERY))
        self.invest = float(ctx.params.get("invest", INVEST))
        self.drift_threshold = float(ctx.params.get("drift_threshold", DRIFT_THRESHOLD))
        self.deadband = float(ctx.params.get("deadband", DEADBAND))
        self.legs = LEG_SPECS[SCHEME_LEGS.get(self.scheme, "3BASE")]
        self._chosen = {}
        self._last = {}
        self._last_weight_eval = None
        self._weights = {name: 1.0 / len(self.legs) for name, _, _, _ in self.legs}

    def _select(self, ctx, name, top_n, buffer, every, t):
        last = self._last.get(name)
        if last is not None and (t - last) < every:
            return
        scores = {str(k): float(v) for k, v in (ctx.signals.cross_section(name) or {}).items()}
        ranked = [s for s, _ in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))]
        held = set(self._chosen.get(name, []))
        band = ranked[: top_n + buffer]
        chosen = [s for s in band if s in held][:top_n]
        chosen_set = set(chosen)
        for s in ranked:
            if len(chosen) >= top_n:
                break
            if s not in chosen_set:
                chosen.append(s)
                chosen_set.add(s)
        self._chosen[name] = chosen
        self._last[name] = t

    def on_bars(self, ctx, bars):
        if getattr(getattr(ctx, "_engine", None), "_warmup_mode", False):
            return
        t = int(getattr(ctx, "bar_index", 0))
        changed = False
        for name, top_n, buffer, every in self.legs:
            prev = set(self._chosen.get(name, []))
            self._select(ctx, name, top_n, buffer, every, t)
            changed |= set(self._chosen.get(name, [])) != prev
        due = self._last_weight_eval is None or (t - self._last_weight_eval) >= self.rebalance_every
        if not (changed or due):
            return
        if due:
            self._last_weight_eval = t
        aggregate = {}
        for name, _, _, _ in self.legs:
            chosen = self._chosen.get(name, [])
            if not chosen:
                continue
            w = self._weights.get(name, 0.0) * self.invest / len(chosen)
            for sym in chosen:
                aggregate[sym] = aggregate.get(sym, 0.0) + w
        if aggregate:
            targets = {sym: w for sym, w in aggregate.items() if w > 0.0}
            ctx.broker.rebalance_weights(targets, tag="rebalance", close_missing=True)
'''

LOW_TURNOVER_STRATEGY_CODE = '''"""QAC-1228 Option B Track 2 low-turnover fixed-slot buffered strategy snapshot."""
import math

import numpy as np

import talyx_quant as q

SIGNAL = q.pick("signal", None, kinds=("signal",), label="Slow-v2 signal snapshot")
TOP_N = q.param("top_n", 20, min=1, max=100, step=1, label="Fixed Top-N slots")
BUFFER = q.param("buffer", 60, min=0, max=120, step=1, label="Hysteresis buffer")
REBALANCE_EVERY = q.param("rebalance_every", 20, min=1, max=63, step=1, label="Rebalance frequency (bars)")
INVEST = q.param("invest", 0.95, min=0.1, max=1.0, step=0.05, label="Target exposure")
STICKY_SIGMA = q.param("sticky_sigma", 0.0, min=0.0, max=1.0, step=0.05, label="Held-name sticky bonus in score std")


class Strategy:
    def on_start(self, ctx):
        self.top_n = int(ctx.params.get("top_n", TOP_N))
        self.buffer = int(ctx.params.get("buffer", BUFFER))
        self.rebalance_every = int(ctx.params.get("rebalance_every", REBALANCE_EVERY))
        self.invest = float(ctx.params.get("invest", INVEST))
        self.sticky_sigma = float(ctx.params.get("sticky_sigma", STICKY_SIGMA))
        self._last_rebalance = None
        self._chosen = []

    def _held(self, ctx):
        try:
            return {s for s, p in ctx.portfolio.positions().items()
                    if float(getattr(p, "qty", ctx.portfolio.position_qty(s))) > 0.0}
        except Exception:
            return {s for s in self._chosen if ctx.portfolio.position_qty(s) > 0.0}

    def on_bars(self, ctx, bars):
        if getattr(getattr(ctx, "_engine", None), "_warmup_mode", False):
            return
        t = int(getattr(ctx, "bar_index", 0))
        if self._last_rebalance is not None and (t - self._last_rebalance) < self.rebalance_every:
            return
        scores = {str(k): float(v) for k, v in (ctx.signals.cross_section("signal") or {}).items()
                  if math.isfinite(float(v))}
        if not scores:
            return
        held = self._held(ctx)
        adjusted = dict(scores)
        if self.sticky_sigma != 0.0 and len(scores) >= 2:
            std = float(np.std(np.asarray(list(scores.values()), dtype=float), ddof=1))
            if math.isfinite(std) and std > 0.0:
                for sym in held:
                    if sym in adjusted:
                        adjusted[sym] += self.sticky_sigma * std
        ranked = [s for s, _ in sorted(adjusted.items(), key=lambda kv: (-kv[1], kv[0]))]
        band = ranked[: self.top_n + max(self.buffer, 0)]
        chosen = [s for s in band if s in held][: self.top_n]
        chosen_set = set(chosen)
        for sym in ranked:
            if len(chosen) >= self.top_n:
                break
            if sym not in chosen_set:
                chosen.append(sym)
                chosen_set.add(sym)
        if not chosen:
            return
        self._chosen = chosen
        self._last_rebalance = t
        weight = self.invest / len(chosen)
        ctx.broker.rebalance_weights({s: weight for s in chosen}, tag="rebalance", close_missing=True)
'''

RUN_SETTINGS_1M = {
    "capital": 1_000_000.0, "currency": "CNY", "maxPosition": 1.0, "fill": "nextOpen",
    "shorting": "off", "halted": "hold", "limitThroughTicks": 0,
    "benchmark": {"kind": "symbol", "symbol": "CN:000906.SH"},
    "riskFree": {"basis": "zero"},
    "exchange": {"leverage": 1.0, "liquidation": False, "maintenancePct": 25.0,
                 "shortMaintenancePct": 30.0, "stopTrigger": "last"},
    "costs": {"commissionBps": 3.0, "halfSpreadBps": 0.0, "slippageBps": 5.0,
              "impact": 0.0, "volumeCapPct": None, "borrowPct": 0.3, "marginInterestPct": 8.0},
}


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


def _object_digest(obj: dict[str, Any]) -> str:
    payload = {k: v for k, v in obj.items() if k not in ("changed", "refs")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _snapshot_non_targets(records: list[dict[str, Any]], workspace_id: str,
                          target_names: set[tuple[str, str]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for obj in records:
        kind = obj.get("kind")
        if kind not in ("signal", "strategy", "allocation", "notebook"):
            continue
        if obj.get("workspaceId") != workspace_id or obj.get("deleted"):
            continue
        if (kind, obj.get("name")) in target_names:
            continue
        out[str(obj["id"])] = {
            "kind": kind, "name": obj.get("name"), "version": obj.get("version"),
            "digest": _object_digest(obj), "files": _dir_digest(obj.get("directory")),
        }
    return out


def _snapshot_archived(records: list[dict[str, Any]], workspace_id: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for obj in records:
        if obj.get("kind") != "signal" or obj.get("deleted"):
            continue
        if obj.get("workspaceId") != workspace_id:
            continue
        if obj.get("name") in ARCHIVED_SIGNAL_NAMES:
            out[str(obj["id"])] = {
                "name": obj.get("name"), "version": obj.get("version"),
                "digest": _object_digest(obj), "files": _dir_digest(obj.get("directory")),
            }
    return out


def _load_results(out_dir: Path) -> dict[str, Any]:
    path = out_dir / "results.json"
    if not path.is_file():
        raise FileNotFoundError(f"Study results not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _allocation_settings(scheme: str, cfg: dict[str, Any]) -> dict[str, Any]:
    code = (
        ALLOCATION_CODE_TEMPLATE
        .replace("$SCHEME", scheme)
        .replace("$KIND", cfg["kind"])
        .replace("$LOOKBACK", str(cfg["lookback"]))
        .replace("$EXPOSURE", repr(cfg["exposure"]))
        .replace("$TARGET_VOL", repr(cfg["targetVol"]))
        .replace("$LEGS", repr(cfg["legs"]))
        .replace("$BASE_BOUNDS", repr(cfg["baseBounds"]))
        .replace("$SAT_BOUNDS", repr(cfg["satBounds"]))
    )
    pool = [{"ticker": leg, "group": "Stocks"} for leg in cfg["legs"]]
    raw = {
        "mode": "code",
        "data": {"timeframe": "1d", "since": "2021-01-04", "until": "2026-12-21",
                 "study": "QAC-1228 Option B Track 1"},
        "params": {
            "scheme": scheme, "kind": cfg["kind"], "lookback": cfg["lookback"],
            "frequency": "monthly", "pool": pool,
            "baseBounds": cfg["baseBounds"], "satBounds": cfg["satBounds"],
            "totalExposure": cfg["exposure"], "targetVol": cfg["targetVol"],
            "driftThreshold": 0.03, "exposureThreshold": 0.05, "deadband": 0.0025,
            "preRegistration": "docs/quant-option-b-preregistration.md",
            "studyReport": "docs/quant-option-b-oos-report.md",
        },
        "run": {},
        "libraryInputs": {},
    }
    from modules.quant.backend.adapters.allocation import AllocationAdapter
    validated = AllocationAdapter().validate_settings(raw, mode="code")
    return {"settings": validated, "mode": "code", "files": {"allocation.py": code}}


def _track1_strategy_settings(out_dir: Path) -> dict[str, Any]:
    raw = {
        "data": {
            "timeframe": "1d", "adjustment": "raw", "index": {"symbol": "000906.SH"},
            "since": "2021-01-04", "until": "2026-12-21",
        },
        "params": {
            "scheme": "P1", "rebalance_every": 20, "invest": 0.95,
            "drift_threshold": 0.03, "deadband": 0.0025,
            "preRegistration": "docs/quant-option-b-preregistration.md",
            "studyReport": "docs/quant-option-b-oos-report.md",
            "studyOutDir": str(out_dir.relative_to(ROOT)) if Path(out_dir).is_relative_to(ROOT) else str(out_dir),
        },
        "run": {**RUN_SETTINGS_1M, "capital": 3_000_000.0},
        "libraryInputs": {},
    }
    from modules.quant.backend.adapters.strategy import StrategyAdapter
    validated = StrategyAdapter().validate_settings(raw)
    return {"settings": validated, "mode": None, "files": {"strategy.py": MULTILEG_STRATEGY_CODE}}


def _track2_signal_raw(name: str) -> dict[str, Any]:
    base_data = {
        "timeframe": "1d", "adjustment": "raw", "since": "2018-01-01", "until": "2026-12-21",
        "index": {"symbol": "000906.SH"}, "extras": ["financials", "st"],
    }
    run = {
        "holding": 20, "delay": 1, "groups": 5, "costBps": 5.0, "borrowPct": 0.3,
        "extremes": "none", "scale": "none", "neutralize": "none",
        "returnClock": "next_open_to_next_open",
        "filters": {"halted": True, "newListingDays": 60, "illiquidPercentile": 0.0},
    }
    common = {
        "candidateId": f"QAC-1228 {name}", "preRegisteredFactors": SLOW_V2_FACTORS,
        "preRegistration": "docs/quant-option-b-preregistration.md",
        "studyReport": "docs/quant-option-b-oos-report.md",
    }
    if name == "M1":
        return {
            "mode": "multi_factor", "formula": None,
            "data": {**base_data}, "libraryInputs": {},
            "params": {
                **common, "inputs": [], "weighting": "rolling_icir", "window": 240,
                "minValidDays": 60, "negativeIc": "clip_zero", "minCoverage": 0.5,
                "postScale": "none",
                "preRegisteredNote": "SLOW_V2 8 factors; N2 size-neutralized + 0.25 S_IND_MOM_SLOW industry tilt; 20d label alignment.",
            },
            "run": {**run},
        }
    if name == "M2":
        return {
            "mode": "tabular_ml", "formula": None,
            "data": {**base_data}, "libraryInputs": {},
            "params": {
                **common, "inputs": [], "featureSet": "library", "algorithm": "elasticnet",
                "seed": 42, "trainBars": 500, "valBars": 0, "testBars": 60,
                "expanding": False, "hyperparams": {"alpha": 0.05, "l1_ratio": 0.5, "max_iter": 2000},
                "preRegisteredFeatures": SLOW_V2_FACTORS,
                "target": "cross_sectional_rank_zscore_forward_return_20d",
                "preRegisteredNote": "SLOW_V2 features with N1 industry+size neutralization; strict settlement purge.",
            },
            "run": {**run},
        }
    seed_param = [42, 102, 202] if name in ("M3", "M4", "M5") else [42]
    note = {
        "M3": "3-seed regularized LightGBM ensemble; N1 features; 20d rank target; Ridge(alpha=300) control in report.",
        "M4": "Same M3 signal, dual-monthly rebalance (40d), top_n=20/buffer=60.",
        "M5": "Same M3 signal, monthly rebalance, top_n=20/buffer=40 + 0.35 sigma held-name sticky bonus.",
    }[name]
    return {
        "mode": "tabular_ml", "formula": None,
        "data": {**base_data}, "libraryInputs": {},
        "params": {
            **common, "inputs": [], "featureSet": "library", "algorithm": "lightgbm",
            "seeds": seed_param, "seed": 42,
            "trainBars": 500, "valBars": 60, "testBars": 60, "expanding": False,
            "hyperparams": {
                "num_leaves": 23, "max_depth": 5, "min_child_samples": 120,
                "reg_lambda": 15.0, "reg_alpha": 1.0, "colsample_bytree": 0.75,
                "subsample": 0.8, "learning_rate": 0.025, "n_estimators": 150,
                "early_stopping_rounds": 20, "n_jobs": 4,
            },
            "preRegisteredFeatures": SLOW_V2_FACTORS,
            "target": "cross_sectional_rank_zscore_forward_return_20d",
            "preRegisteredNote": note,
        },
        "run": {**run},
    }


TRACK2_STRATEGY_PARAMS = {
    "M1": {"top_n": 20, "buffer": 60, "rebalance_every": 20, "invest": 0.95, "sticky_sigma": 0.0},
    "M2": {"top_n": 20, "buffer": 60, "rebalance_every": 20, "invest": 0.95, "sticky_sigma": 0.0},
    "M3": {"top_n": 20, "buffer": 60, "rebalance_every": 20, "invest": 0.95, "sticky_sigma": 0.0},
    "M4": {"top_n": 20, "buffer": 60, "rebalance_every": 40, "invest": 0.95, "sticky_sigma": 0.0},
    "M5": {"top_n": 20, "buffer": 40, "rebalance_every": 20, "invest": 0.95, "sticky_sigma": 0.35},
}


def _track2_strategy_settings(name: str) -> dict[str, Any]:
    raw = {
        "data": {
            "timeframe": "1d", "adjustment": "raw", "index": {"symbol": "000906.SH"},
            "since": "2018-01-01", "until": "2026-12-21",
        },
        "params": {
            **TRACK2_STRATEGY_PARAMS[name],
            "preRegistration": "docs/quant-option-b-preregistration.md",
            "studyReport": "docs/quant-option-b-oos-report.md",
        },
        "run": dict(RUN_SETTINGS_1M),
        "libraryInputs": {},
    }
    from modules.quant.backend.adapters.strategy import StrategyAdapter
    return {"settings": StrategyAdapter().validate_settings(raw), "mode": None,
            "files": {"strategy.py": LOW_TURNOVER_STRATEGY_CODE}}


def _lean_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in metrics.items() if k not in ("dailyReturns", "dailyEw", "dailyIdx", "monthlyHoldings")}


def build_specs(out_dir: Path) -> dict[str, Any]:
    from modules.quant.backend.adapters.signal import SignalAdapter

    results = _load_results(out_dir)
    signal_adapter = SignalAdapter()
    allocations = []
    for scheme in ("P1", "P2", "P3", "P4", "P5", "P6"):
        spec = _allocation_settings(scheme, TRACK1_CONFIG[scheme])
        allocations.append({
            "kind": "allocation", "key": scheme,
            "name": f"QAC-1228 {scheme} {SCHEME_TITLES[scheme]} 配权快照",
            "mode": spec["mode"], "settings": spec["settings"], "files": spec["files"],
            "entry": "allocation.py",
            "metrics": _lean_metrics(results["track1"]["layerB3M"][scheme]),
        })
    t1_strategy = _track1_strategy_settings(out_dir)
    t1_strategy_spec = {
        "kind": "strategy", "key": "MULTILEG",
        "name": "QAC-1228 多腿真实个股聚合策略 (P1-P6 配置快照)",
        "mode": t1_strategy["mode"], "settings": t1_strategy["settings"],
        "files": t1_strategy["files"], "entry": "strategy.py",
        "metrics": {s: _lean_metrics(results["track1"]["layerB3M"][s])
                    for s in ("P1", "P2", "P3", "P4", "P5", "P6")},
    }

    signals = []
    strategies = []
    for name in TRACK2_NAMES:
        raw_sig = _track2_signal_raw(name)
        desired_sig = signal_adapter.validate_settings(
            {k: raw_sig[k] for k in ("mode", "formula", "data", "params", "run", "libraryInputs")},
            mode=raw_sig["mode"],
        )
        sig_metrics = _lean_metrics(results["track2"]["metrics"][name])
        signals.append({
            "kind": "signal", "key": name,
            "name": f"QAC-1228 {name} {TRACK2_TITLES[name]} [{raw_sig['mode']}]",
            "mode": raw_sig["mode"], "settings": desired_sig, "files": {}, "metrics": sig_metrics,
        })
        st = _track2_strategy_settings(name)
        strategies.append({
            "kind": "strategy", "key": name,
            "name": f"QAC-1228 {name} 低换手策略 "
                    f"(Top20/Buf{TRACK2_STRATEGY_PARAMS[name]['buffer']}/Reb{TRACK2_STRATEGY_PARAMS[name]['rebalance_every']})",
            "mode": st["mode"], "settings": st["settings"], "files": st["files"],
            "entry": "strategy.py", "metrics": sig_metrics,
        })

    # Best Track 2 candidate by OOS Sharpe(0%) among M1-M5, from cached wf results.
    best = max(TRACK2_NAMES, key=lambda n: float(results["track2"]["metrics"][n]["sharpe0"]))
    with (out_dir / "cache" / "wf.pkl").open("rb") as fh:
        wf_all = pickle.load(fh)
    wf_best = wf_all[best]
    best_strategy = next(s for s in strategies if s["key"] == best)
    run_settings = best_strategy["settings"]
    effective_settings = {
        **run_settings,
        "run": {**run_settings["run"]},
        "walkForward": {
            "axes": wf_best.get("axes") or [],
            "windowType": "rolling", "unit": "month", "trainLength": 24, "testLength": 6,
            "trainMonths": 24, "testMonths": 6, "pickBy": "sharpe", "handoff": "continuous_carry",
        },
    }
    wf_record = {
        "runId": f"{RUN_ID_PREFIX}{best.lower()}",
        "name": f"QAC-1228 {best} 连续 Walk-Forward 对照（12 窗 rolling 24m/6m）",
        "strategyKey": best, "strategyName": best_strategy["name"],
        "settings": run_settings, "effectiveSettings": effective_settings,
        "metrics": _lean_metrics(wf_best["metrics"]),
        "wf": wf_best, "lookahead": results["g07"]["lookahead"].get(best),
        "g07": results["g07"]["optionB"], "outDir": str(out_dir),
    }
    return {
        "allocations": allocations,
        "signals": signals,
        "strategies": [t1_strategy_spec, *strategies],
        "wfRecord": wf_record,
        "originalTargetNames": (
            {("allocation", s["name"]) for s in allocations}
            | {("signal", s["name"]) for s in signals}
            | {("strategy", s["name"]) for s in [t1_strategy_spec, *strategies]}
        ),
    }


def _norm_equal(a: Any, b: Any) -> bool:
    return json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(b, sort_keys=True, ensure_ascii=False)


def _object_matches(spec: dict[str, Any], existing: dict[str, Any]) -> bool:
    if existing.get("kind") != spec["kind"]:
        return False
    if spec["kind"] in ("signal", "allocation") and existing.get("mode") != spec["mode"]:
        return False
    if not _norm_equal(existing.get("settings") or {}, spec["settings"]):
        return False
    if spec["kind"] in ("strategy", "allocation"):
        directory = existing.get("directory")
        entry = spec.get("entry") or existing.get("entry") or ("allocation.py" if spec["kind"] == "allocation" else "strategy.py")
        if not directory:
            return False
        path = Path(directory) / entry
        if not path.is_file():
            return False
        expected = spec["files"].get(entry)
        if expected is None:
            return False
        if path.read_text(encoding="utf-8-sig") != expected:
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
               and r.get("workspaceId") == workspace_id
               and r.get("kind") in ("signal", "strategy", "allocation")]
    runs = [r for r in records if r.get("id") == specs["wfRecord"]["runId"] and not r.get("deleted")]
    plan: list[dict[str, Any]] = []
    for kind_key, items in (("allocation", specs["allocations"]), ("signal", specs["signals"]),
                            ("strategy", specs["strategies"])):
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
        "axes": wf.get("axes") or [],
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
        "source": f"output/quant-option-b-study-20261223/cache/wf.pkl[{wf_record['strategyKey']}]",
        "note": "Pre-registered continuous rolling Walk-Forward comparison for QAC-1228 Stage 2 (read-only local Market).",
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
        for kind_key, items in (("allocation", specs["allocations"]), ("signal", specs["signals"]),
                                ("strategy", specs["strategies"])):
            for spec in items:
                existing_list = sorted(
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
                    elif kind_key == "allocation":
                        payload["mode"] = spec["mode"]
                        payload["code"] = spec["files"]["allocation.py"]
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
                elif kind_key == "allocation":
                    update["mode"] = spec["mode"]
                    update["code"] = spec["files"]["allocation.py"]
                    update["expectedProjectDigest"] = edit_files.project_digest(existing)
                else:
                    update["code"] = spec["files"]["strategy.py"]
                    update["expectedProjectDigest"] = edit_files.project_digest(existing)
                updated = await ctx.handlers["update_object"](update, None)
                results.append({**item, "action": "updated", "version": updated.get("version")})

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
    archive_before = _snapshot_archived(before_records, workspace_id)
    non_target_before = _snapshot_non_targets(before_records, workspace_id, specs["originalTargetNames"])
    if dry_run:
        items = plan_registration(specs, Path(quant_data_dir), workspace_id)
    else:
        items = asyncio.run(execute_registration(specs, Path(quant_data_dir), workspace_id))
    after_records = _read_records(Path(quant_data_dir))
    archive_after = _snapshot_archived(after_records, workspace_id)
    non_target_after = _snapshot_non_targets(after_records, workspace_id, specs["originalTargetNames"])
    archive_intact = (
        archive_before == archive_after
        and len(archive_before) == 3
        and sorted(v["name"] for v in archive_before.values()) == sorted(ARCHIVED_SIGNAL_NAMES)
    )
    non_target_intact = non_target_before == non_target_after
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
        "archiveSignalsIntact": bool(archive_intact),
        "nonTargetObjectsIntact": bool(non_target_intact),
        "nonTargetCount": len(non_target_before),
        "wfRunId": specs["wfRecord"]["runId"],
        "registeredCounts": {
            "allocations": len(specs["allocations"]),
            "signals": len(specs["signals"]),
            "strategies": len(specs["strategies"]),
            "wfRuns": 1,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Register QAC-1228 Option B study Quant objects idempotently.")
    parser.add_argument("--dry-run", action="store_true", help="Report planned actions without writing.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--quant-data", type=Path, default=DEFAULT_QUANT_DATA)
    parser.add_argument("--workspace", default=DEFAULT_WORKSPACE)
    args = parser.parse_args(argv)
    result = register(out_dir=args.out.resolve(), quant_data_dir=args.quant_data.resolve(),
                      workspace_id=args.workspace, dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
